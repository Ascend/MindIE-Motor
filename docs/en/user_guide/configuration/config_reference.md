# Full Parameter Description of the user_config.json Configuration File

This document describes in detail all configurable items of components such as Controller and Coordinator in the `user_config.json` configuration file. Its structure corresponds one-to-one with the structure of `examples/features/config_sample.json`.
During deployment, the system merges the corresponding modules in `user_config.json` into the component runtime configuration. Unconfigured fields use code default values, and explicit user configurations override the default values. Only configurations in the [hot update allowlist](update_config_whitelist.md) support runtime updates; changes to static candidate addresses, target ports, and ETCD connection configurations require restarting the corresponding process. The configuration file is located in the `model_configs/` directory (for example, `model_configs/vllm/user_config.json`). Select the corresponding configuration based on the engine type and model actually used.

## motor_deploy_config

`motor_deploy_config` holds deployment and resource settings, read by deployment tools and runtime components. The K8s deployment tool uses it to generate resources and inject environment variables; for how Docker candidate probing config is read, see [Service Discovery Config](#service-discovery-config). Example:

```json
"motor_deploy_config": {
  "deploy_mode": "infer_service_set",
  "p_instances_num": 1,
  "d_instances_num": 1,
  "single_p_instance_pod_num": 1,
  "single_d_instance_pod_num": 1,
  "p_pod_npu_num": 16,
  "d_pod_npu_num": 16,
  "image_name": "",
  "job_id": "mindie-motor",
  "hardware_type": "800I_A3",
  "weight_mount_path": "/mnt/weight/",
  "tls_config": { ...
  }
}
```

**Table 1** `motor_deploy_config` field parameter description

| Configuration Item | Type | Description |
|--------|------|------|
| deploy_mode | string | Deployment mode. Options: `infer_service_set`, `multi_deployment`, `single_container`, and `rbg`; default value: `infer_service_set`. When set to `rbg`, RoleBasedGroup is used as the deployment backend and `rbg_config` is enabled. The deployment mode of a deployed service cannot be switched using `--update_config` or `--update_instance_num`. |
| p_instances_num | int | Number of P instances. Range: [1,16] for InferServiceSet / multi_deployment; 0 allowed on initial RBG deployment, but at least 1 after manual scaling. |
| d_instances_num | int | Number of D instances. Range: [1,16] for InferServiceSet / multi_deployment; 0 allowed on initial RBG deployment and can be scaled down to 0 manually. |
| single_p_instance_pod_num | int | Number of Pods corresponding to a single P instance. Value range: greater than or equal to 1. |
| single_d_instance_pod_num | int | Number of Pods corresponding to a single D instance. Value range: greater than or equal to 1. |
| p_pod_npu_num | int | Number of NPU cards occupied by a single P instance Pod. Each Pod supports a maximum of 16 cards. |
| d_pod_npu_num | int | Number of NPU cards occupied by a single D instance Pod. Each Pod supports a maximum of 16 cards. |
| image_name | string | Default inference image (must include the runtime environment such as MindIE Motor and vLLM). It is used when Controller / Coordinator / Prefill / Decode do not configure `image_name` separately. |
| job_id | string | Deployment task name, also used as the K8s namespace, for example, "mindie-motor". |
| hardware_type | string | Hardware type: <ul><li>Atlas 800I A2: `800I_A2`</li><li>Atlas 800I A3: `800I_A3`</li><li>Ascend 950PR&950DT products: `Ascend950`</li></ul> The `nodeSelector` of the Atlas 800I A2 / Atlas 800I A3 contains `accelerator: huawei-Ascend910` and `accelerator-type` (the accelerator is the same for the Atlas 800I A2 and the Atlas 800I A3, so `accelerator-type` must be used to distinguish the product form); for Ascend 950PR&950DT products, it is `accelerator: huawei-npu` without `accelerator-type`.<br>**Recommended as mandatory in master/standby and fault tolerance scenarios**: when not configured, the hardware is treated as unknown by default, and linkdown (CardNetworkUnhealthy) faults are stored according to the legacy behavior and may suppress ENGINE_DEAD faults and block engine restart; after the field is configured as a non-Atlas 800I A2 (such as 800I_A3), link false alarms are ignored as noise and no longer affect fault tolerance decisions. |
| auto_gen_hccl_root_info | boolean | Used only for A5 engine Pods. When omitted or `false`, `/etc/hccl_rootinfo.json` is mounted from the host; when `true`, the mount is omitted and the file is generated at runtime. |
| weight_mount_path | string | Model weight mount path on the host. The `model` path in the container must be consistent with this mount path, for example, `"/mnt/weight/"`. When the standard deployer is used, this path is mounted to both the P/D (or Union) engine and the Coordinator; after `context_budget_mode: "on"` is enabled, the Coordinator must also be able to read the tokenizer files in `engine_config.model`. This field uses `hostPath`, so this path must exist on all nodes to which the Coordinator may be scheduled, or its scheduling scope must be restricted through `coordinator_node_selector`. |
| tls_config | object | Optional; TLS-related configuration, including five types: `mgmt_tls_config`, `infer_tls_config`, `etcd_tls_config`, `grpc_tls_config`, and `observability_tls_config`. |
| rbg_config | object | RoleBasedGroup configuration that takes effect only when `deploy_mode` is `rbg`. See the following table for subfields. |
| service_discovery_config | object | Optional; static candidate and periodic probe configuration for Docker-only callers. No target probing is enabled by default. See the following section for details. |

When `deploy_mode` is set to `rbg`, the deployer uses the RoleBasedGroup of `workloads.x-k8s.io/v1alpha2` as the deployment backend. For prerequisites such as the RBG controller, CRD, and Volcano, and for complete limitations, see the [RBG Deployment Guide](../../../../examples/deployer/lib/rbg/README.md). The following is an example of the main fields in `motor_deploy_config.rbg_config`:

```json
"motor_deploy_config": {
  "deploy_mode": "rbg",
  "rbg_config": {
    "name": "vllm",
    "logical_service_name": "vllm",
    "gang_scheduling": true,
    "scheduler_name": "volcano",
    "restart_policy_by_role": {
      "prefill": "RecreateRoleInstanceOnPodRestart",
      "decode": "RecreateRoleInstanceOnPodRestart"
    }
  }
}
```

`rbg_config` supports the following main fields:

| Configuration Item | Type | Description |
|--------|------|------|
| name | string | RoleBasedGroup name, used as the Pod name prefix, the prefix of the RBG-native Headless Service, and the value of the `rbg.workloads.x-k8s.io/group-name` label. If not configured, `logical_service_name` is used; if neither is configured, `vllm` is ultimately used. It must be a DNS label of no more than 63 characters. |
| logical_service_name | string | Infix of the service name, defaulting to `vllm`; it must be a DNS label of no more than 63 characters. |
| gang_scheduling | bool | Whether to enable group-level Gang Scheduling. It defaults to `true` for the first deployment. Volcano is required when enabled. All enabled Roles must use the same scheduler and the same per-instance hardware scheduling policy, and Role dependencies cannot be configured. |
| scheduler_name | string | The `schedulerName` written to the Pod template. It defaults to `volcano` for the first deployment. It must be `volcano` when Gang Scheduling is enabled; when Gang Scheduling is disabled and no Ascend hardware scheduling annotation is used, it can be set to `default-scheduler`. |
| restart_policy_by_role | object | Instance handling policy after a Pod restart, configured by engine Role. Keys use full Role names (such as `prefill` and `decode`), and values support `None` and `RecreateRoleInstanceOnPodRestart`. The latter is the default in most cases; Decode/Union Roles that meet DP degradation conditions default to and can only use `None`. |
| coordinated_policy | object | Optional cross-Role coordinated scaling/rolling update policy, corresponding to `CoordinatedPolicy.spec.policies`. When omitted, the default `engine-scaling` rule is generated. This field is not equivalent to the top-level HPA automatic scaling configuration `scaling_policy`. |

RBG currently does not support selecting a supernode affinity scheduling policy. The Prefill, Decode, and Encode Roles can select target nodes through `prefill_node_selector`, `decode_node_selector`, and `encode_node_selector` respectively; the Union Role currently does not provide a custom `nodeSelector` configuration entry.

In RBG mode, `p_instances_num`, `d_instances_num`, `e_instances_num`, and `hybrid_instances_num` map to the `replicas` of the Prefill, Decode, Encode, and Union Roles respectively; the corresponding `single_*_instance_pod_num` indicates the number of Pods contained in each RoleInstance. A replica count of 0 is allowed for the initial deployment; during manual scaling, only Decode can be scaled down to 0.

HPA automatic scaling is configured through the top-level `scaling_policy` in `user_config.json`; cross-Role coordination policies are configured through `rbg_config.coordinated_policy`. For complete configurations and deployment examples, see [PD Aggregation Deployment](../deployment/k8s/pd_aggregation_deployment.md#deploying-in-rbg-mode), [vLLM PD Disaggregation Deployment](../deployment/k8s/pd_disaggregation_deployment.md#deploying-in-rbg-mode), [SGLang PD Disaggregation Deployment](../deployment/k8s/pd_disaggregation_sglang.md#deploying-in-rbg-mode), and [Automatic Elastic Scaling](../features/scaling_deployment/auto_scaling.md#rbg-automatic-scaling).

### Service Discovery Configuration<a id="service-discovery-config"></a>

The configuration path is `motor_deploy_config.service_discovery_config`. It is loaded at startup by Docker-only callers, and the corresponding process must be restarted after changes. If the entire object is omitted or `"probe_ips": {}` is retained, each target continues to use its original access method; if a non-empty list is filled in for a target, probing is enabled only for that target. This configuration does not create replicas, does not automatically enable master/standby for components, and does not require callers to connect to ETCD.

| Configuration Item | Type | Default Value | Description |
| --- | --- | --- | --- |
| probe_ips | object | `{}` | Only the `controller` and `coordinator` targets are supported. The two targets are configured independently, and a target that is not filled in retains its original access method. |
| probe_ips.controller | array[string] | Not configured | Candidate Controller IP addresses. When filled in, the list must be non-empty and contain no duplicates; one IP also enables probing. |
| probe_ips.coordinator | array[string] | Not configured | Candidate Coordinator IP addresses; the same list rules apply. Candidates include the active and standby instances. |
| probe_interval_seconds | number | `2.0` | Interval in seconds from the completion of one probe of a member to the next probe. |
| probe_timeout_seconds | number | `1.0` | HTTP connection and read timeout in seconds; it is not the total time limit for the entire response. |
| max_staleness_seconds | number | `6.0` | Maximum time in seconds for which a probe result can be used, counted from the time the probe is initiated; expired results are not used for target selection. |

All three time parameters must be finite positive numbers. Candidates accept only IP addresses, not domain names, URLs, port suffixes, unspecified addresses, or multicast addresses; IPv6 uses IP literals without square brackets. For cross-host deployment, enter host IP addresses reachable from the caller. When no candidate is available, the caller follows the original error handling and does not fall back to a fixed address or the first item in the list.

Candidate members share the corresponding component port. The following fields are all read from **the same user_config.json local to the caller**; configuration files on other machines or peer containers are not read:

| Enabled Candidate | Field That Must Be Explicitly Configured | Constraint |
| --- | --- | --- |
| Controller | `motor_controller_config.api_config.controller_api_port` | All Controller candidates use the same port, ranging from `1` to `65535`. |
| Coordinator | `motor_coordinator_config.api_config.coordinator_api_mgmt_port` | All Coordinator candidates use the same management port, ranging from `1` to `65535`; additionally set `motor_coordinator_config.port_allocator_config.enable=false` explicitly. |
| Coordinator, with metrics proxy enabled on Controller | `motor_coordinator_config.api_config.coordinator_obs_port` | Required when `motor_controller_config.observability_config.observability_enable=true`; all candidates use the same observability port. |

After probing is enabled, ports cannot rely on code default values. The deployer must ensure that the listening port, the externally exposed port, and the caller configuration are consistent. Controller and Coordinator can use different ports. For same-node deployment, the deployer handles listening port conflicts. The inference port is still managed by the original configuration; this configuration does not select a target for external inference clients.

For CLI candidate parameters, mutual exclusion rules, and deployment steps, see the [Docker Active/Standby Deployment Guide](../deployment/docker/ha.md).

## ETCD Configuration Rules Shared by Controller / Coordinator<a id="etcd-addresses"></a>

Connection addresses are configured under the two components respectively, while the TLS switch and client certificate are shared in the deployment configuration. The field ownership is as follows:

| Configuration Path | Content | Effective Method |
| --- | --- | --- |
| `motor_controller_config.etcd_config` | Controller ETCD address, port, and server identity | Loaded at startup; restart Controller after changes |
| `motor_coordinator_config.etcd_config` | Coordinator ETCD address, port, and server identity | Loaded at startup; restart Coordinator after changes |
| `motor_deploy_config.tls_config.etcd_tls_config` | TLS switch, CA, client certificate, and private key path shared by both components | Restart the relevant components after the connection protocol or certificate path is changed |

The `etcd_config` of both components follows the same rules:

- New configurations use a non-empty `etcd_hosts` array. With one element, a domain name or IP can be used; with multiple elements, they must be static IP addresses of the same address family. Both single-address and multi-address configurations can use plaintext or TLS.
- The legacy `etcd_host` string is supported and converted to a single-element list at load time. When both fields are configured, `etcd_hosts` must be exactly the same as `[etcd_host]`; otherwise an error is reported. Configure only one of the two fields.
- `etcd_port` is shared by all addresses. Addresses do not include a protocol or port; IPv6 can use IP literals with or without square brackets. Different ETCD addresses must belong to the same ETCD cluster.
- The default address is `["etcd.default.svc.cluster.local"]` and the default port is `2379`. The static list is loaded at startup, and the corresponding component must be restarted after changes.

The TLS switch is located at `motor_deploy_config.tls_config.etcd_tls_config.enable_tls`, independent of component management API TLS, the master/standby switch, and candidate probe configuration. Enable it as required by the server configuration. When disabled, plaintext is used, and no certificate, private key, or `etcd_tls_server_name` is required, nor is a certificate file mount. Enabling master/standby still automatically enables ETCD persistence according to the original rules.

When TLS is enabled, use `ca_file`, `cert_file`, and `key_file` in the same `etcd_tls_config` to specify the CA, client certificate, and matching password-free PEM private key; these are all in-container paths. The ETCD client does not use `passwd_file` to decrypt the private key. Files are mounted by the deployment, and configuration paths do not trigger automatic mounting.

`etcd_tls_server_name` is located in each component's `etcd_config` and defaults to `""`. When TLS is enabled with multiple IPs, you must specify a common DNS SAN name, for example `motor-etcd.internal`; the separate server certificate of each ETCD member must contain this name and pass validation by the configured CA. Connections still use IP addresses; this name is used only for TLS identity verification and requires no DNS resolution or changes to the ETCD `--name`. When a single address is used and this field is left empty, the original verification behavior is retained, and legacy K8s configurations need no modification.

The ETCD server must match the client protocol and authentication configuration. For server access requirements, client file preparation, and mounting steps, see the [Docker Active/Standby Deployment Guide](../deployment/docker/ha.md#etcd-mtls).

## Component-Level Kubernetes Labels and Annotations<a id="additional-labels-annotations"></a>

The following component configurations support adding custom metadata to the generated Kubernetes resources at the top level through `additional_labels` and `additional_annotations`:

| Component Configuration | Effective Component |
|----------|----------|
| motor_controller_config | Controller |
| motor_coordinator_config | Coordinator |
| motor_engine_prefill_config | Prefill Engine |
| motor_engine_decode_config | Decode Engine |
| motor_engine_encode_config | Encode Engine |
| motor_engine_union_config | Union Engine |
| kv_cache_store_config | KV Cache Store |
| kv_conductor_config | KV Conductor |
| mf_store_config | MF Store |

A configuration example is as follows:

```json
"motor_controller_config": {
  "additional_annotations": {
    "motor-component": "controller"
  },
  "additional_labels": {
    "motor-component": "controller"
  }
}
```

| Configuration Item | Type | Description |
|--------|------|------|
| additional_annotations | object | Optional; key-value pairs to be added to the `metadata.annotations` of the component workload and its Pod template. Not added by default. When a custom key has the same name as an existing key in the template, the value configured here takes precedence. Keys and values must comply with the Kubernetes Annotation specification. |
| additional_labels | object | Optional; key-value pairs to be added to the `metadata.labels` of the component workload and its Pod template. Not added by default. Except for deployer-reserved labels, when a custom key has the same name as an existing key in the template, the value configured here takes precedence. Keys and values must comply with the Kubernetes Label specification. |

The preceding fields modify only the metadata of the workload and its Pod template, not other resources such as the corresponding Service. In `single_container` deployment mode, all components share the same workload, and custom metadata is configured through `motor_coordinator_config`.

>[!NOTE] Note
>
>`app` is a deployer-reserved label and cannot be configured through `additional_labels`; the main deployment process rejects such configurations before generating resources. Do not overwrite other system Labels generated by the deployer, such as component identifiers and workload selectors. This feature does not synchronously modify `spec.selector`, and overwriting such Labels may cause the workload to fail to be created or fail to match Pods.

## Component-Level Template Override (templateSpec)<a id="template-spec"></a>

The following component configurations support overriding the default workload of the role at the top level through `template_spec` (`templateSpec` is also accepted, with `template_spec` taking precedence):

| Component Configuration | Effective Component | multi_deployment Mode | infer_service_set Mode |
|----------|----------|----------------------|------------------------|
| motor_controller_config | Controller | Deployment | InferServiceSet controller role |
| motor_coordinator_config | Coordinator | Deployment | InferServiceSet coordinator role |
| motor_engine_prefill_config | Prefill Engine | Deployment | InferServiceSet prefill role |
| motor_engine_decode_config | Decode Engine | Deployment | InferServiceSet decode role |
| motor_engine_encode_config | Encode Engine | Deployment | InferServiceSet encode role |
| motor_engine_union_config | Union Engine | Deployment | InferServiceSet union role |
| kv_cache_store_config | KV Cache Store | Deployment | InferServiceSet kv-cache-store role |
| kv_conductor_config | KV Conductor | Deployment | InferServiceSet kv-conductor role |
| mf_store_config | MF Store | Deployment | Not applicable |

A configuration example is as follows:

```json
"motor_engine_prefill_config": {
  "template_spec": {
    "metadata": {
      "labels": {
        "custom-label": "prefill"
      }
    },
    "spec": {
      "template": {
        "spec": {
          "terminationGracePeriodSeconds": 120
        }
      }
    }
  }
}
```

| Configuration Item | Type | Description |
|--------|------|------|
| template_spec | object | Optional; override fragment of the role workload. In `multi_deployment` mode, it has the same structure as a Deployment, starting from top-level fields (`metadata`, `spec`, and so on). In `infer_service_set` mode, it has the same structure as the InferServiceSet role object, starting from role-level fields (`spec`, `services`, and so on). Not all fields need to be defined. Merge rules: dictionary fields are recursively merged to override template values; lists whose elements are all objects (such as `containers` and `tolerations`) are recursively merged by index, and fields not mentioned in the override element retain the template value, while extra elements in a longer override list are appended; other types (scalar lists, mixed lists, empty lists, and so on) are replaced as a whole; undefined fields retain their template values. The `templateSpec` spelling is also accepted; when both are present, `template_spec` takes precedence. |

The field precedence from highest to lowest is: 1) scattered component fields (such as `image_name` and `additional_labels`); 2) `template_spec`; 3) the default template. That is, fields generated by the deployer, such as images, environment variables, and scheduling constraints, always follow the scattered fields, and `template_spec` does not override them.

>[!NOTE] Note
>
>In `multi_deployment` mode, `template_spec` applies only to the role workload (Deployment) document and does not modify other resources such as Services or RBAC in the template; in `infer_service_set` mode, it applies to the corresponding role object in the InferServiceSet. Do not override the role `name`. This field is not supported in `single_container` deployment mode.

## motor_controller_config

A configuration example of the motor_controller_config field is as follows:

```json
"motor_controller_config": {
  "logging_config": {
    "log_level": "INFO",
    "log_max_line_length": 8192,
    "log_format": "(%(processName)s pid=%(process)d) %(levelname)s %(asctime)s [%(name)s][%(fileinfo)s:%(lineno)d] %(message)s",
    "log_date_format": "%m-%d %H:%M:%S",
    "host_log_dir": "/root/ascend/log",
    "log_rotation_size": 20,
    "log_rotation_count": 10,
    "log_compress": false,
    "log_compress_level": 6,
    "log_max_total_size": 200,
    "log_cleanup_interval": 1800,
    "third_party_log_levels": {
      "default": "WARNING"
    }
  },
  "api_config": {
    "controller_api_host": "127.0.0.1",
    "controller_api_dns": "mindie-motor-controller-service.mindie-motor.svc.cluster.local",
    "controller_api_port": 1026,
    "observability_api_port": 1027
  },
  "instance_config": {
    "instance_assemble_timeout": 600,
    "instance_assembler_check_interval": 30,
    "instance_assembler_cmd_send_interval": 30,
    "instance_manager_check_interval": 1,
    "instance_heartbeat_timeout": 10,
    "instance_expired_timeout": 1200,
    "send_cmd_retry_times": 3
  },
  "event_config": {
    "event_consumer_sleep_interval": 1.0,
    "coordinator_heartbeat_interval": 10.0
  },
  "fault_tolerance_config": {
    "enable_fault_tolerance": true,
    "strategy_center_check_interval": 10,
    "configmap_namespace": "kube-system",
    "configmap_prefix": "mindx-dl-deviceinfo-",
    "k8s_cert_path": "",
    "enable_scale_p2d": true,
    "enable_fast_recovery": false,
    "enable_hbm_uce_recovery": true,
    "enable_token_reinference": true,
    "enable_no_fault_code_recovery": true,
    "hbm_uce_clearance_timeout_sec": 60,
    "scale_p2d_d_instance_reinit_wait_timeout": 60
  },
  "observability_config": {
    "observability_enable": false,
    "metrics_ttl": 5,
    "normalize_http_errors": true
  },
  "standby_config": {
    "enable_master_standby": false,
    "master_standby_check_interval": 5,
    "master_lock_ttl": 15,
    "master_lock_retry_interval": 5,
    "master_lock_max_failures": 3,
    "master_lock_key": "/controller/master_lock"
  },
  "etcd_config": {
    "etcd_host": "etcd.default.svc.cluster.local",
    "etcd_port": 2379,
    "etcd_timeout": 5,
    "etcd_lb_policy": "round_robin",
    "enable_etcd_persistence": false
  },
  "port_allocator_config": {
    "enable": true,
    "scan_range": 100,
    "probe_timeout_seconds": 0.5,
    "remote_check_timeout_seconds": 1.0,
    "bind_host": "0.0.0.0"
  },
  "precision_auto_recovery_enabled": false,
  "additional_annotations": {
    "motor-component": "controller"
  },
  "additional_labels": {
    "motor-component": "controller"
  }
}
```

**Table 2** motor_controller_config field parameter description

| Configuration Item | Type | Description |
|--------|------|------------------|
| **logging_config field** |-|-|
| log_level | string | Log level, default value: INFO.<ul><li>DEBUG</li><li>INFO</li><li>WARNING</li><li>ERROR</li></ul>|
| log_max_line_length | int | Maximum length of a single log entry, truncated if exceeded. Default value: 8192. |
| log_format | string | Log format template, supports Python logging placeholders. Default value: "(%(processName)s pid=%(process)d) %(levelname)s %(asctime)s \[%(name)s][%(fileinfo)s:%(lineno)d] %(message)s". |
| log_date_format | string | Log date format, default value: "%m-%d %H:%M:%S". |
| host_log_dir | string | Log storage path, default value: "/root/ascend/log".|
| log_rotation_size | int | Log dump file size, default value: 20.|
| log_rotation_count | int | Log dump file count, default value: 10.|
| log_compress |bool| Whether to enable log compression, default value: false.|
| log_compress_level |int| Log compression level, default value: 6.|
| log_max_total_size |int| Total size of log files, unit: MB, default value: 200.|
| log_cleanup_interval |int| Log cleanup interval, unit: seconds, default value: 1800.|
| third_party_log_levels | object | Third-party log level mapping. Keys are third-party logger names, and values can be `DEBUG`, `INFO`, `WARNING`, or `ERROR`; `default` specifies the level for third-party loggers that are not individually configured. Default value: `{"default": "WARNING"}`. For example: `{"default": "WARNING", "httpx": "ERROR"}`.|
| **api_config field** |-|-|
| controller_api_host | string | Controller API listening address (IP or hostname), default value: 127.0.0.1 (or Env.pod_ip). |
| controller_api_dns | string | Controller API domain name, default value: "mindie-motor-controller-service.mindie-motor.svc.cluster.local".|
| controller_api_port | int | Controller API port, default value: 1026. |
| observability_api_port | int | Controller observability API port, default value: 1027.|
| **instance_config field** |-|-|
| instance_assemble_timeout | int | Maximum wait time for instances to become ready, unit: seconds, default value: 600. |
| instance_assembler_check_interval | int | Interval for polling instance assembly status, unit: seconds, default value: 30. |
| instance_assembler_cmd_send_interval | int | Interval for sending assembly commands to instances, unit: seconds, default value: 30. |
| instance_manager_check_interval | int | Instance status inspection interval, unit: seconds, default value: 1. |
| instance_heartbeat_timeout | int | If no instance heartbeat is received within this duration, the instance is considered abnormal, unit: seconds, default value: 10. |
| instance_expired_timeout | int | If an instance remains idle beyond this duration, it is cleaned up, unit: seconds, default value: 1200. |
| send_cmd_retry_times | int | Number of retries when sending a command to an instance fails, default value: 3. |
| **event_config field** |-|-|
| event_consumer_sleep_interval | float | Event queue polling interval, that is, the wait time after each event is processed, unit: seconds, default value: 1.0. |
| coordinator_heartbeat_interval | float | Heartbeat reporting interval between Controller and Coordinator, unit: seconds, default value: 10.0. |
|<a id="fault_tolerance_config"></a>**fault_tolerance_config field**|-|-|
| enable_kv_migration | bool | Master switch for KV Cache Store migration. Default value: false. After it is enabled, reconfiguration migration or active scale-in migration is enabled as needed. After changing the master switch, redeploy the Controller and engine Pods. |
| enable_kv_migration_on_reconfiguration | bool | Attempt migration before full-instance fault reconfiguration. Default value: false. The global migration switch and fault tolerance must be enabled at the same time. Migration is not triggered when fast recovery or engine relaunch succeeds. The legacy field `enable_hw_evacuate_migration` is still read. When both fields are configured, this field takes precedence. |
| kv_migration_timeout_sec | int / float | Migration budget in seconds. Default value: 30. Value range: [1,600]. Reconfiguration is timed per instance, and active scale-in is timed per exiting Pod. When active scale-in migration is enabled, the engine workload must be regenerated and applied after changing the budget to update the Pod termination grace period. |
| enable_fault_tolerance | bool | Whether to enable Motor Controller fault self-healing (advanced RAS), default value: true. Values are as follows:<ul><li>true: enabled</li><li>false: disabled</li></ul>This field is neither equivalent to nor automatically passed through as the `--enable-fault-tolerance` of the vLLM development branch. |
| strategy_center_check_interval | int | Strategy center polling interval, unit: seconds, default value: 10. |
| configmap_namespace |string|ConfigMap namespace, default value: "kube-system".|
| configmap_prefix |string|ConfigMap prefix, default value: "mindx-dl-deviceinfo-".|
| k8s_cert_path |string|Security certificate path, empty by default.|
| enable_scale_p2d | bool | Whether to enable ScaleP2D elastic scaling, default value: true. Values are as follows:<ul><li>true: enabled</li><li>false: disabled</li></ul> |
| enable_fast_recovery | bool | Master switch for fast recovery. Default value: false. After it is enabled, `enable_fault_tolerance` and the corresponding branch switches must also be enabled. When disabled, the normal recovery path is used directly. |
| enable_hbm_uce_recovery | bool | Default value: true. 1801 + software UNHEALTHY; one abort retry, independent code clearing; on failure with successful clearing, switch to relaunch, otherwise reconfigure. |
| enable_token_reinference | bool | Default value: true. Lingqu 0x00F1FEF5 / 0x08520003 + software UNHEALTHY; reuses the two rounds of no-fault-code fast recovery and the relaunch fallback, without waiting for code clearing. |
| enable_no_fault_code_recovery | bool | Default value: true. UNHEALTHY with no HBM/Lingqu code and no severe hardware blockage; first retry without abort, then retry once with abort only after all DP ranks fail explicitly; on failure, fall back to relaunch. |
| hbm_uce_clearance_timeout_sec | int | Deadline in seconds to wait for all devices on the node to clear 1801 independently after HBM fast recovery. Default value: 60. This check is also performed when engine recovery fails. |
| recovery_round_timeout_sec | int | Timeout in seconds to wait for all DP ranks to become HEALTHY in each round. Default value: 120. Value range: 10–3600. A timeout in the first round does not trigger a second round; no-fault-code/token cases switch to relaunch, and HBM falls back based on the code clearing result. |
| recovery_poll_interval_sec | float | Status polling interval. Default value: 1 second. Value range: 0.1–60. |
| engine_relaunch_stability_sec | int | Observation window of consecutive NORMAL status after a no-fault-code/token relaunch. Default value: 60 seconds. Value range: 1–3600. A recurrence within the window switches to reconfiguration. |
| scale_p2d_d_instance_reinit_wait_timeout |int|Maximum time to wait for the D instance to self-recover (reinitialize) before ScaleP2D performs preemption, unit: seconds, default value: 60.<br>During the waiting period, if the D instance recovers to initial/active, ScaleP2D is no longer executed; after timeout, if the D instance is still in a preemptible state such as inactive, the subsequent P instance selection process continues.|
| enable_dp_scale_up | bool | DP scale-up switch. Default value: false. It must be enabled together with the scale-down switch `enable_dp_scale_down`. The recovery interface `/controller/fault_tolerance/recover` is available only when both switches are true. |
| enable_dp_scale_down | bool | Master switch for Controller to uniformly control DP domain scale-in, default value: false. It applies to both Prefill and Decode instances and does not need to be configured repeatedly in `motor_engine_prefill_config` or `motor_engine_decode_config`. The existing Controller master switch `enable_fault_tolerance` defaults to true; if it is explicitly disabled, the overall FT process (including DP scale-in) is not executed, but Controller startup is not blocked. This switch does not automatically enable engine-side FT, external-lb, MC2 Mask, EP, or EPLB. When engine capabilities are insufficient, FtGate rejects the scale-in and enters the original fault recovery process.<br>When the DP master switches, `engine_config.data-parallel-master-port` is used as the store base port; NodeManager generates the current round's `dp_store_port` based on "base port + the new master's global DP rank". For example, when the base port is 29500, DP1 and DP2 becoming master will use 29501 and 29502 respectively, to avoid reusing a listening port that is still occupied during consecutive master switches within the same Pod. This port is used only when the current master is removed and a master re-election occurs; scale-in rounds where the master remains unchanged do not rebuild the TCPStore. When DP scale-in is enabled, the port range `[data-parallel-master-port, data-parallel-master-port + dp_size - 1]` must be reserved, and the configuration loading phase validates that this range does not exceed 65535. |
| fault_collection_timeout_seconds | float | Timeout in seconds for the Controller to collect engine fault status within the same DP domain. Value range `(0, 600]`, default value: 120.0. Fast recovery and scale-in share this window, counted from the first `UNHEALTHY` or `DEAD`; later reports do not extend it. A policy is selected immediately when all statuses arrive; if not all arrive before the timeout, reconfiguration is performed. Fast recovery for UNHEALTHY pauses new scheduling and retains in-flight requests; DEAD follows the instance removal process. This value is no longer derived from the engine `cpu-distributed-timeout-seconds`. |
| dp_scale_down_config.request_timeout_sec | float | Timeout for Controller to call the NodeManager FT interface, unit: seconds, value range `(0, 60]`, default value: 11.0. This value must leave response margin for NodeManager's default 5-second request to the engine.|
| dp_scale_down_config.poll_interval_sec | float | Interval for querying engine FT status during scale-in execution, unit: seconds, value range `(0, 60]`, default value: 1.0.|
| dp_scale_down_config.execution_deadline_sec | float | Motor-side deadline for waiting for the engine to complete scale-in recovery, unit: seconds, value range `[1, 600]`, default value: 30.0. If still recovering when the deadline is reached, it directly enters the original fault recovery process. These parameters apply only to the scale-in phase; timeouts in the scale-up phase use maximum values by default.|
| **observability_config field**|-|-|
| observability_enable |bool|Whether to enable observability, default value: false. Values are as follows:<ul><li>true: enabled</li><li>false: disabled</li></ul>|
| metrics_ttl |int|metrics query interval, unit: seconds, default value: 5.|
| normalize_http_errors | bool | Whether to unify the HTTP error format of the Controller observability query interface. For the format, see [HTTP Error Response](../api/README.md#http-error-response). Default value: `true`. The Controller must be restarted after changes. |
| **standby_config field**|-|-|
| enable_master_standby | bool | Whether to enable Controller master/standby. Options: `true` / `false`, default value: `false`. |
| master_standby_check_interval | int | Master/standby role probe interval (seconds), default value: `5`. |
| master_lock_ttl | int | Lease duration for the master node to hold the lock on ETCD (seconds), default value: `15`. |
| master_lock_retry_interval | int | Retry interval for acquiring the lock when contending for master (seconds), default value: `5`. |
| master_lock_max_failures | int | If consecutive master contention failures exceed this count, give up and switch, default value: `3`. |
| master_lock_key | string | Lock path of the master node in ETCD; the prefix `/controller/` is automatically added at runtime, default value: `/master_lock` (actually `/controller/master_lock`). |
| **etcd_config field** |-|-|
| etcd_hosts | array[string] | ETCD address list, default value: `["etcd.default.svc.cluster.local"]`. A single address supports a domain name or IP; multiple addresses support static IPs of the same address family. For details, see [ETCD Address Configuration](#etcd-addresses). |
| etcd_host | string | Legacy single-address input, converted to a single-element `etcd_hosts`. When both fields are configured, only the same single address is allowed; otherwise an error is reported. |
| etcd_port | int | ETCD port, default value: `2379`. |
| etcd_tls_server_name | string | TLS server identity, default value: `""`. When TLS is enabled with multiple IPs, this must be a DNS SAN name common to all member server certificates; when a single address is used, leave it empty to retain the original verification method. It is not used when TLS is disabled. |
| etcd_timeout | int | ETCD operation timeout duration (seconds), default value: `5`.|
| etcd_lb_policy | string | ETCD load balancing policy, default value: round_robin.|
| enable_etcd_persistence | bool | Whether to enable ETCD persistence. Options: `true` / `false`, default value: `false`. |
| **port_allocator_config field** |-|-|
| enable |bool|Whether to enable automatic port allocation, default value: true.|
| scan_range |int|Port scanning range, default value: 100.|
| probe_timeout_seconds |float|Probe timeout duration, default value: 0.5.|
| remote_check_timeout_seconds |float|Remote detection timeout duration, default value: 1.0.|
| bind_host |string|Bind host address, default value: 0.0.0.0.|
|**precision_auto_recovery_enabled**|bool|Whether to terminate the Decode instance in the alarm after receiving the precision anomaly alarm `0xFC001009`. Options: `true` / `false`, default value: `false`. When disabled, only the alarm is retained.|
| **additional_annotations** | object | Optional; custom Annotations for the Controller workload and its Pod template. |
| **additional_labels** | object | Optional; custom Labels for the Controller workload and its Pod template. |
| image_name | string | Optional; Controller container image. If not specified, `motor_deploy_config.image_name` is used. **Takes effect only in Kubernetes deployment**; Docker deployment does not support specifying images per component and uniformly uses `motor_deploy_config.image_name`. |

## motor_coordinator_config

A configuration example of the motor_coordinator_config field is as follows:

```json
"motor_coordinator_config": {
  "logging_config": {
    "log_level": "INFO",
    "log_max_line_length": 8192,
    "log_file": null,
    "log_format": "(%(processName)s pid=%(process)d) %(levelname)s %(asctime)s [%(name)s][%(fileinfo)s:%(lineno)d] %(message)s",
    "log_date_format": "%m-%d %H:%M:%S",
    "host_log_dir": "/root/ascend/log",
    "log_rotation_size": 20,
    "log_rotation_count": 10,
    "log_compress": false,
    "log_compress_level": 6,
    "log_max_total_size": 200,
    "log_cleanup_interval": 1800,
    "third_party_log_levels": {
      "default": "WARNING"
    }
  },
  "prometheus_metrics_config": {
    "reuse_time": 3,
    "enable_kv_store_metrics": false,
    "kv_store_metrics_endpoint": ""
  },
  "profiling_config": {
    "enable": false,
    "request_timeout_seconds": 10.0,
    "max_targets": 1024
  },
  "exception_config": {
    "reschedule_config": {
      "enable": false
    },
    "max_retry": 5,
    "transport_max_retry": null,
    "retry_delay": 0.2,
    "first_token_timeout": 600,
    "decode_first_token_timeout": 480,
    "infer_timeout": 3600,
    "upstream_error_body_max_bytes": 65536
  },
  "circuit_config": {
    "enable": true,
    "failure_threshold": 3,
    "base_timeout_s": 30.0,
    "max_timeout_s": 300.0
  },
  "context_budget_mode": "off",
  "render_config": {
    "enable": false,
    "backend": "rust",
    "enable_token_only_decode": false,
    "endpoint": {
      "host": "127.0.0.1",
      "port": 8100
    },
    "timeout_ms": 5000,
    "image_name": "",
    "launch_args": {}
  },
  "token_obfuscation_config": {
    "enable": false,
    "vocab_size": 151936,
    "token_white_list": [151643, 151644, 151645, 151646, 151647, 151648, 151649, 151650, 151651, 151652, 151653, 151654, 151655, 151656, 151657, 151658, 151659, 151660, 151661, 151662, 151663, 151664, 151665, 151666, 151667, 151668, 198, 2610, 525, 264, 10950, 17847, 13, 872, 77091, 8948, 271],
    "seed_content": "",
    "image_config": {
      "enable": false,
      "model_path": "",
      "patch_size": 0,
      "merge_size": 0,
      "longest_edge": 0,
      "shortest_edge": 0,
      "temporal_patch_size": 0
    }
  },
  "scheduler_config": {
    "prefill_scheduler_type": "load_balance",
    "decode_scheduler_type": "load_balance",
    "enable_pd_separation_fallback_to_hybrid": true,
    "endpoint_instance_score_weight": 0.05,
    "dynamic_bucket_length_scales": [],
    "dynamic_bucket_load_scales": [],
    "dynamic_bucket_boundaries": [32768],
    "dynamic_bucket_medians": [],
    "dynamic_bucket_counts": [],
    "dp_stats_window": 60,
    "kv_affinity": {
      "mode": "unified",
      "load_weight": 1.0,
      "overlap_credit": 1.0,
      "prefill_load_scale": 1.0,
      "load_gate_topn": 0,
      "w_npu": 1.0,
      "w_cpu": 1.0,
      "w_disk": 0.0,
      "w_cpu_remote": 0.0,
      "w_disk_remote": 0.0,
      "hit_rate_threshold": 0.0
    },
    "kv_conductor_config": {
      "conductor_service": "",
      "http_server_port": 13333,
      "query_encoding": "msgpack",
      "global_hit": false,
      "block_size": 128,
      "engine_type": "vLLM",
      "model_path": "",
      "store_backend": "",
      "pool_endpoint": "",
      "npu_endpoint": "",
      "cpu_endpoint": "",
      "disk_endpoint": "",
      "endpoint": "",
      "replay_endpoint": "",
      "re_register_interval_sec": 0
    }
  },
  "count_tokens_config": {
    "timeout_seconds": 30.0,
    "max_inflight": 32
  },
  "inference_workers_config": {
    "num_workers": 4,
    "worker_metaserver_base_port": 12000,
    "normalize_http_errors": true
  },
  "timeout_config": {
    "request_timeout": 30,
    "connection_timeout": 10,
    "read_timeout": 15,
    "write_timeout": 15,
    "keep_alive_timeout": 60,
    "engine_client_keepalive_expiry": 3.0
  },
  "api_key_config": {
    "enable_api_key": false,
    "valid_keys": [],
    "header_name": "Authorization",
    "key_prefix": "Bearer ",
    "skip_paths": [
      "/",
      "/docs",
      "/favicon.ico",
      "/instances/refresh",
      "/liveness",
      "/metrics",
      "/openapi.json",
      "/readiness",
      "/redoc",
      "/startup",
      "/v1/metaserver"
    ],
    "encryption_algorithm": "PBKDF2_SHA256"
  },
  "mgmt_api_key_config": {
    "enable_api_key": false,
    "api_key_file": ""
  },
  "rate_limit_config": {
    "enable_rate_limit": false,
    "provider": "simple",
    "max_requests": 1000,
    "window_size": 60,
    "scope": "global",
    "skip_paths": [
      "/docs",
      "/favicon.ico",
      "/liveness",
      "/metrics",
      "/openapi.json",
      "/readiness",
      "/redoc",
      "/startup",
      "/v1/metaserver"
    ],
    "error_message": "too many requests, please try again later",
    "error_status_code": 429,
    "max_request_body_size": 0,
    "olc_config_path": ""
  },
  "standby_config": {
    "enable_master_standby": false,
    "master_standby_check_interval": 5,
    "master_lock_ttl": 15,
    "master_lock_retry_interval": 5,
    "master_lock_max_failures": 3,
    "master_lock_key": "/coordinator/master_lock"
  },
  "etcd_config": {
    "etcd_host": "etcd.default.svc.cluster.local",
    "etcd_port": 2379,
    "etcd_timeout": 5,
    "etcd_lb_policy": "round_robin",
    "enable_etcd_persistence": false
  },
  "aigw_model": null,
  "api_config": {
    "coordinator_api_host": "127.0.0.1",
    "coordinator_api_dns": "mindie-motor-coordinator-service.mindie-motor.svc.cluster.local",
    "coordinator_api_infer_dns": "mindie-motor-coordinator-service.mindie-motor.svc.cluster.local",
    "coordinator_api_obs_dns": "mindie-motor-coordinator-service.mindie-motor.svc.cluster.local",
    "coordinator_api_infer_port": 1025,
    "coordinator_api_mgmt_port": 1026,
    "coordinator_obs_port": 1027
  },
  "tracer_config": {
    "endpoint": "",
    "root_sampling_rate": 1.0,
    "remote_parent_sampled": 1.0,
    "remote_parent_not_sampled": 1.0,
    "local_parent_sampled": 1.0,
    "local_parent_not_sampled": 1.0
  },
  "precision_detection_config": {
    "precision_clear_threshold": 10
  },
  "port_allocator_config": {
    "enable": true,
    "scan_range": 100,
    "probe_timeout_seconds": 0.5,
    "remote_check_timeout_seconds": 1.0,
    "bind_host": "0.0.0.0"
  },
  "_errors": [],
  "worker_index": null,
  "additional_annotations": {
    "motor-component": "coordinator"
  },
  "additional_labels": {
    "motor-component": "coordinator"
  }
}
```

**Table 3** motor_coordinator_config field parameter description

| Configuration Item | Type | Description |
|--------|------|------------------|
| context_budget_mode | string | Before request routing, use the model tokenizer to calculate the number of prompt tokens, and clip the actually effective `max_tokens` / `max_completion_tokens` to the model's remaining context. Applicable to `load_balance`, `round_robin`, and `kv_cache_affinity`. Optional values: `off` (default) or `on`; when `on` is enabled, the P/D engine configuration must provide `model` and `max_model_len`. |
| **render_config field** |-|-|
| enable | bool | Whether to enable vLLM Render. When explicitly configured, this value takes precedence; when not configured, Render is enabled by default for vLLM Prefill deployments using `kv_cache_affinity` scheduling and disabled in other scenarios. After it is enabled, the Coordinator preferentially calls Render; when Render is unavailable, times out, or the interface is unsupported, it falls back to the local tokenizer, and request validation errors (400/422, as well as 404 with a structured error response) are returned directly to the client. vLLM 0.30+ adds the `--enable-scale-out` gate for token-only Generate, and Motor automatically enables it for P/D/Union engines when supported, without manual configuration. |
| backend | string | Render backend: `rust` (default, runs `vllm-rs render`) or `python` (runs `vllm launch render`). The selected image or local environment must provide the corresponding executable. Rust does not provide a separate Derender. |
| enable_token_only_decode | bool | Whether to make Decode for both streaming and non-streaming requests uniformly use token-only Generate and Derender. Default value: `false`; in this case, Render still participates in pre-routing tokenization and PD Prefill, and Decode uses the vLLM native OpenAI interface. When set to `true`, both types of requests switch to token-only; for version requirements, see "Render Usage Restrictions". Data obfuscation requires it to be set to `true`. |
| endpoint | object | Address for the Coordinator to connect to Render. The default is `127.0.0.1:8100`. K8s sidecar and coordinator-only deployments allow only `127.0.0.1`, `localhost`, and `::1`; a standalone Docker container can use a remote address, and the listening address is determined by the deployment method. |
| timeout_ms | int | HTTP timeout duration for Render, Derender, and health checks, unit: milliseconds. Default value: `5000`. |
| image_name | string | Render Sidecar image. When configured, this independent image is used; when empty, `motor_deploy_config.image_name` is reused. Empty by default. |
| launch_args | object | Startup arguments of the selected backend, default `{}`. The model directory and service name are also configured here. A complete deployment inherits only engine parameters supported by that backend, and explicit parameters override default values; explicitly filled unsupported parameters cause an error when the startup command is generated. The Python backend additionally defaults to `renderer_num_workers=4` and `hf_overrides.quantization_config=null`; Rust does not inject these defaults. The address and port are still configured through `endpoint`. For inheritance rules, deployment differences, and examples, see [Render Tokenization Deployment](../features/inference_scheduling/render.md). |
| launch_args.model | string | Model directory in the Render environment. A complete deployment inherits Prefill/Union by default and can be explicitly overridden; it is required when Render is enabled in coordinator-only mode, and no value is derived from the engine configuration. It is converted to a model positional argument at startup. |
| launch_args.served_model_name | string/array | Served model name accepted by Render. A complete deployment inherits the engine by default, and an explicit value must be consistent with the engine; it is required in coordinator-only mode. |
| **token_obfuscation_config field** |-|-|
| enable | bool | Whether to enable token obfuscation that works with the data obfuscation weights. Default value: `false`. Requires `render_config.enable=true` and `render_config.enable_token_only_decode=true`. After it is enabled, streaming and non-streaming vLLM Render token-only requests are supported, and any obfuscation or Render failure rejects the request without falling back to native OpenAI inference. |
| model_path | string | Optional; explicitly specify the served weight directory (used to read `vocab_size` from it). Empty by default, in which case `motor_engine_{prefill,decode,encode,union}_config.engine_config.model` is used (it must be explicitly specified when multiple models coexist). |
| vocab_size | int | Obfuscation vocabulary size. **Default value: `0` (not configured)**; when not configured, it is read from `config.json` in the weight directory (for multimodal models, `text_config.vocab_size` is used; for text-only models, the top-level `vocab_size` is used), and an explicit configuration always takes precedence. It must be consistent with the weight obfuscation parameters (for Qwen3-32B / Qwen3-VL, it is `151936`). |
| token_white_list | list[int] | Token IDs that do not participate in permutation (special tokens, etc.). Empty by default; when token obfuscation is enabled, it must be explicitly configured and must be consistent with the weight obfuscation parameters; for the 37 allowlist tokens used by the Qwen3-32B / Qwen3-VL verification weights, see [Data Obfuscation Inference (PMCC)](../features/maintenance_testing_security/data_obfuscation.md#usage-examples). This parameter **cannot be derived from the model directory** and can only be provided by the weight obfuscation party. |
| seed_content | string | Data obfuscation factor. Empty by default; when token obfuscation is enabled, it must be explicitly configured. This value can restore the vocabulary permutation, must be kept with the same permissions as the obfuscated weights, injected through controlled configuration, and must not be committed to a code repository or written to logs. |
| **token_obfuscation_config.image_config field** |-|-|
| enable | bool | Whether to perform data obfuscation on the multimodal image tensors returned by Render (matching the visual part of the data obfuscation weights). Default value: `false`. After it is enabled, the Coordinator calls the SDK's `image_render_obf` on the tensor payload of each modality in `features.kwargs_data`, and then forwards the obfuscated payload to the engine; when Render is not enabled or the SDK throws an error, the request fails (fail closed), and plaintext tensors are not sent to the engine. The correctness of the obfuscation result (permutation content and payload format) is guaranteed by the SDK, and the Coordinator does not parse or validate the structure. **Requires `render_config.enable=true` and `render_config.enable_token_only_decode=true`**, is independent of `token_obfuscation_config.enable`, and shares the same `seed_content`. |
| model_path | string | Optional; explicitly specify the served weight directory (used to read geometric parameters from it). Empty by default, in which case `motor_engine_{prefill,decode,encode,union}_config.engine_config.model` is used (it must be explicitly specified when multiple models coexist). |
| patch_size | int | Visual patch side length. **Default value: `0` (not configured)**; when not configured, it is read from `preprocessor_config.json` in the weight directory, and an explicit configuration always takes precedence. It must be consistent with the `patch_size` used during weight obfuscation (for Qwen3-VL, it is `16`). |
| merge_size | int | Patch merge multiple. **Default value: `0` (not configured)**; when not configured, it is read from the weight directory, and an explicit configuration takes precedence. It is consistent with the image processor's `merge_size` (for Qwen3-VL, it is `2`). |
| longest_edge | int | Maximum number of image pixels. **Default value: `0` (not configured)**; when not configured, it is read from the weight directory (supporting `size.longest_edge` and the legacy `max_pixels`), and an explicit configuration takes precedence. For Qwen3-VL, it is `16777216`. |
| shortest_edge | int | Minimum number of image pixels. **Default value: `0` (not configured)**; when not configured, it is read from the weight directory (supporting `size.shortest_edge` and the legacy `min_pixels`), and an explicit configuration takes precedence. For Qwen3-VL, it is `65536`. |
| temporal_patch_size | int | Temporal-dimension patch length. **Default value: `0` (not configured)**; when not configured, it is read from the weight directory, and an explicit configuration takes precedence. It is consistent with the video/image processor's `temporal_patch_size` (for Qwen3-VL, it is `2`). |
| log_level | string | Log level. Default value: INFO<ul><li>DEBUG</li><li>INFO</li><li>WARNING</li><li>ERROR</li></ul> |
| log_max_line_length | int | Maximum length of a single log entry, truncate if exceeded. Default value: 8192. |
| log_format | string | Log format template, supports Python logging placeholders. Default value: "(%(processName)s pid=%(process)d) %(levelname)s %(asctime)s \[%(name)s][%(fileinfo)s:%(lineno)d] %(message)s". |
| log_date_format | string | Log date format. Default value: "%m-%d %H:%M:%S". |
| host_log_dir| string | Log storage path, default value: "/root/ascend/log".|
| log_rotation_size | int | Log dump file size, default value: 20.|
| log_rotation_count | int |Log dump file count, default value: 10.|
| log_compress |bool| Whether to enable log compression, default value: false.|
| log_compress_level |int|Log compression level, default value: 6.|
| log_max_total_size |int|Total log file size, unit: MB, default value: 200.|
| log_cleanup_interval |int|Log cleanup interval, unit: seconds, default value: 1800.|
| third_party_log_levels |object|Third-party log level mapping. Keys are third-party logger names, and values can be `DEBUG`, `INFO`, `WARNING`, or `ERROR`; `default` specifies the level for third-party loggers that are not individually configured. Default value: `{"default": "WARNING"}`. For example: `{"default": "WARNING", "httpx": "ERROR"}`.|
| **prometheus_metrics_config field** |-|-|
| reuse_time | int | Background collection period, unit: seconds, default value: 3. |
| enable_kv_store_metrics |bool|Whether to pull metrics from the KV pooling backend (MemCache / Mooncake). It is automatically enabled when `kv_cache_store_config` is configured, without manual enabling; this field is used only when the automatic behavior needs to be explicitly overridden, default value: false.|
| kv_store_metrics_endpoint |string|URL of the KV pooling metrics. It is automatically assembled when `kv_cache_store_config` is configured (`http://{KVS_MASTER_SERVICE}:{KV_CACHE_STORE_PORT}/metrics`), without manual configuration; this field is used only when the automatically generated URL needs to be explicitly overridden, empty by default.|
| **profiling_config field** |-|Coordinator unified Profiling (performance collection) interface configuration. For interface details, see [Profiling Interfaces](../api/profiling_interface.md).|
| enable |bool|Whether to enable the Coordinator unified Profiling interface, default value: false. When false, `/profiling/start` and `/profiling/stop` return HTTP 404. After it is enabled, the engine still requires `engine_config.profiler-config`.|
| request_timeout_seconds |float|Timeout in seconds for the Coordinator to call `/start_profile` and `/stop_profile` on a single engine, default value: 10.0.|
| max_targets |int|Maximum number of targets (instance-DP) that can be parsed from a single Profiling request, default value: 1024. HTTP 400 is returned when the limit is exceeded.|
| **exception_config field** |-|-|
| max_retry | int | Maximum number of retries after a request fails. Default value: `5`. |
| transport_max_retry | int/null | Maximum number of attempts for Coordinator transport failures; when `null`, `max_retry` is used. Default value: `null`. |
| retry_delay | float | Waiting time before each retry (seconds). Default value: `0.2`. |
| first_token_timeout | int | Timeout duration for waiting for the first token to be returned (seconds). Default value: `600`. |
| decode_first_token_timeout | int | Timeout duration for a streaming Decode request to wait for the first token to be returned (seconds). Default value: `480`. It applies only to Decode streaming forwarding; other scenarios still use the original timeout configuration. When deployed with `deploy.py`, this field automatically uses the finally effective `VLLM_MOONCAKE_ABORT_REQUEST_TIMEOUT` of Prefill: `motor_engine_prefill_env` takes precedence, otherwise it falls back to `motor_common_env`. |
| infer_timeout | int | Total timeout duration of a single inference request (seconds). In non-streaming scenarios, it applies to a single forwarding; in streaming scenarios, it serves as the overall wall-clock timeout of the entire streaming request (counted from request arrival, and after timeout the request is interrupted and 504 is returned). Default: `3600`. |
| upstream_error_body_max_bytes | int | Maximum number of bytes of the engine HTTP error body passed through to the client, and the buffer limit for HTTP error format normalization of the inference interface (not less than 64 KiB), to avoid returning oversized error responses. Default value: `65536`. |
| **reschedule_config field** |-|-|
| enable | bool | Switch for the request rescheduling feature. Default value: `false`.<br>Model recomputation is handled by the engine side, and this configuration does not control engine-side recomputation; `recompute_enabled` is only a legacy compatibility alias of `reschedule_enabled`; `recompute_max_retry` has been removed and will be ignored. |
| **circuit_config field** |-|-|
| enable | bool | Master switch for Coordinator self-circuit breaking. After it is disabled, request failures are no longer counted and instances are never circuit-broken. Default value: `true`. Configuration changes take effect only after the Coordinator is restarted. |
| failure_threshold | int | Circuit breaking is triggered after the number of consecutive failures reaches this value (any success during the period resets the count to zero). Default value: `3`. |
| base_timeout_s | float | Duration of the first circuit break (seconds), which is also the base of the exponential backoff of the circuit break duration; each re-circuit-break / probe failure grows by a factor of `2^(circuit break count - 1)`. Default value: `30.0`. |
| max_timeout_s | float | Upper limit of the circuit break duration (seconds). Default value: `300.0`. |
| **scheduler_config field** |-|-|
| prefill_scheduler_type | string | Scheduling type of Prefill / Encode / Union instances, default value: load_balance. Options: `load_balance` / `round_robin` / `kv_cache_affinity` / `dynamic_bucket`. When `dynamic_bucket` is selected, Prefill / Union instances are bucketed by input token count and Encode falls back to `load_balance`. |
| decode_scheduler_type | string | Scheduling type of Decode instances, default value: load_balance. Optional values: `load_balance` / `round_robin` / `dynamic_bucket`; for dynamic bucketing, see [Dynamic Bucket Scheduling](../features/inference_scheduling/dynamic_bucket.md). The enumeration also accepts `kv_cache_affinity`, but Decode instances are still selected by load_balance and a warning is printed at startup. |
| policy_plugin | list[object] | Optional instance/endpoint sorting plugins, default `[]`. Configure the plugin name and parameters by role. When not configured or the plugin is unavailable, the built-in policy is used. For configuration methods and restart requirements, see [Scheduler Policy Plugin](../features/inference_scheduling/scheduler_policy_plugin.md). |
| scheduler_type | string | **Deprecated**. Existing configurations can still be used; when read, the value is migrated to `prefill_scheduler_type` and `decode_scheduler_type` that are not separately configured, and a warning is printed. It is recommended to configure `prefill_scheduler_type` and `decode_scheduler_type` separately; the legacy `scheduler_type=dynamic_bucket` enables dynamic bucketing for both scheduling planes. |
| enable_pd_separation_fallback_to_hybrid | bool | In PD disaggregation scenarios, when no compatible and non-circuit-broken P/D pair exists, whether to allow degradation to hybrid routing, default value: `true`. When reading the configuration, if either Prefill or Decode has PP > 1, or Decode enables `additional_config.recompute_scheduler_enable` (also supported nested in `scheduler_config`), this field is forcibly set to `false` and a warning is printed. When the configuration file does not contain engine configuration, disable it manually based on the actual engine parameters. The candidate priority is Union → Prefill → Decode; the Decode fallback applies only to vLLM instances that report the `decode_colocation` capability, and when disabled, 503 is returned when no compatible pair exists. |
| endpoint_instance_score_weight | float | Average load weight of instances during endpoint-priority load balancing. Default value: `0.05`. |
| dynamic_bucket_length_scales | list[float] | List of scaling coefficients for the length factor of each bucket. When omitted or empty, each bucket uses `1.0`; otherwise, the length must equal the number of buckets and each item must be a finite value greater than `0`. Item `i` controls the switching slope of bucket `i` near the feature length. |
| dynamic_bucket_load_scales | list[float] | List of scaling coefficients for the load factor of each bucket. When omitted or empty, each bucket uses `4.0`; otherwise, the length must equal the number of buckets and each item must be a finite value greater than `0`. When switching to bucket `j`, item `j` is used, and the load ratio midpoint for switching to a longer bucket is `1 / dynamic_bucket_load_scales[j]`. |
| dynamic_bucket_boundaries | list[int] | Bucket upper bounds (tokens), default `[32768]`, and cannot be empty. The length plus one is the number of buckets. Values must be strictly increasing positive integers; the last bucket has no upper bound. For example, `[32768, 65536, 131072]` means four buckets: `0-32K`, `32K-64K`, `64K-128K`, and `128K+`. With one element, there are two buckets: `0-32K` and `32K+`. |
| dynamic_bucket_medians | list[int] | Feature length of each bucket (tokens), default `[]`. The length must equal the number of buckets. Each item must be greater than the lower bound of the corresponding bucket and strictly increasing. When omitted, bounded buckets use the interval midpoint and the last bucket uses "lower bound + 2 × width of the previous bucket"; with the default single boundary `[32768]`, the value is `[16384, 98304]`. |
| dynamic_bucket_counts | list[int] | Number or proportional weight of **instances** in each bucket, default `[]`. The length must equal the number of buckets and each item must be no less than `0`. When the sum equals the total instance count, allocations are exact; otherwise they are proportional. When all values are `0` or omitted, instances are divided equally, with remainders assigned to later buckets. All endpoints of an instance follow the bucket of that instance. The isolation granularity is the number of instances, not the number of cards / DP ranks; a single instance with multiple endpoints cannot be split across buckets. For details, see [Dynamic Bucket Scheduling](../features/inference_scheduling/dynamic_bucket.md) and [Legacy Dynamic Bucket Fields](#scheduler_config-legacy-dynamic-bucket-fields). |
| dp_stats_window | int | Window (seconds) for worker 0 to periodically print the per-DP successfully submitted request count and SHM `active_tokens`, output on the same line (`dp_stats` log). Independent of KV affinity hit statistics, effective under all deployment and scheduling types; default `60`; `0` disables it. |
| kv_affinity | object | KV Cache affinity scheduling parameters (see the table below) |
| **kv_affinity field** |-|-|
| mode | string | Sub-strategy when any role uses `kv_cache_affinity`: `unified` (default) or `load_gated`. |
| load_weight | float | Real-time load weight of endpoints in unified mode. Default value: `1.0`. |
| overlap_credit | float | Discount coefficient of the cache prefix on the prefill cost. Default value: `1.0`. |
| prefill_load_scale | float | Prefill cost weight (after affinity discount) in unified mode. Default value: `1.0`. |
| load_gate_topn | int | In load_gated mode, first retain the N endpoints with the lowest load and then perform affinity selection; when `0`, it falls back to `2`. Default value: `0`. |
| w_npu | float | Weight of mutually exclusive NPU hit blocks. Default value: `1.0`. |
| w_cpu | float | Weight of mutually exclusive CPU hit blocks. Default value: `1.0`. |
| w_disk | float | Weight of mutually exclusive Disk hit blocks. Default value: `0.0`. |
| w_cpu_remote | float | Weight of global CPU hits in the shared pool that exceed local coverage. `0` means cross-node hits are not counted, and `1.0` means they are treated as local reuse. Default value: `0.0`. Enable only when all nodes can access the same pooling backend. |
| w_disk_remote | float | Weight of global Disk hits in the shared pool that exceed local coverage. Default value: `0.0`. Node-isolated SSDs should keep this at `0`. |
| hit_rate_threshold | float | Affinity hit rate threshold, value range `[0, 1]`. The default `0` only disables this threshold, while other fallbacks still take effect. When greater than 0, the maximum weighted prefix hit rate of all candidates must be **strictly greater than** this threshold; if equal, it also falls back to `load_balance`, and `1` always falls back. The threshold is calculated before `load_gated` filtering and does not guarantee that the final endpoint itself exceeds the threshold. |
| **scheduler_config Legacy Dynamic Bucket Fields (deprecated, still compatible)** |-|-|
| dynamic_bucket_border | int | **Deprecated**. Legacy initial boundary (tokens) between long and short requests. When only legacy fields are present, it migrates to `dynamic_bucket_boundaries=[border]`, default `32768`. |
| dynamic_bucket_short_median | int | **Deprecated**. Legacy short-bucket feature length. When only legacy fields are present, it is written to `dynamic_bucket_medians[0]`, default `16384`. |
| dynamic_bucket_long_median | int | **Deprecated**. Legacy long-bucket feature length. When only legacy fields are present, it is written to `dynamic_bucket_medians[1]`, default `98304`. |
| dynamic_bucket_length_scale | float | **Deprecated**. Legacy length factor scaling. When only legacy fields are present, it is broadcast to both buckets in `dynamic_bucket_length_scales`, default `1.0`. |
| dynamic_bucket_load_scale | float | **Deprecated**. Legacy load factor scaling. When only legacy fields are present, it is broadcast to both buckets in `dynamic_bucket_load_scales`, default `4.0`. |
| dynamic_bucket_short_bucket_count | int | **Deprecated**. Legacy short-bucket count or ratio numerator. When only legacy fields are present, it is written to `dynamic_bucket_counts[0]`, default `0`. Counted by instance now. |
| dynamic_bucket_long_bucket_count | int | **Deprecated**. Legacy long-bucket count or ratio numerator. When only legacy fields are present, it is written to `dynamic_bucket_counts[1]`, default `0`. Counted by instance now. |
| **count_tokens_config field** |-|-|
| timeout_seconds | float | Total time limit in seconds from reading the request body to completing forwarding for Anthropic Count Tokens. It must be a finite positive number. Default value: `30.0`. |
| max_inflight | int | Maximum number of concurrent count-forwarding requests processed by each Inference Worker. It must be a positive integer. Default value: `32`. HTTP 429 is returned when the limit is reached. |
| **inference_workers_config field** |-|-|
| num_workers | int | Number of data-plane workers in the Coordinator, default value: 4. |
| worker_metaserver_base_port | int | Starting port of the metaserver of each Inference Worker during vLLM layerwise/trigger PD. Default value: `12000`. Worker `i` listens on `base+i` and exposes only `POST /v1/metaserver`. Set to `0` to disable. It must be ensured that `base+num_workers-1 <= 65535`. Handoff and trigger cannot be mixed in the same cluster. The listening address prefers `POD_IP`; otherwise `coordinator_api_host` is used (loopback is not bound). It can still start when `coordinator_api_host=0.0.0.0`/`::`; when using Trigger, `POD_IP` or a reachable `coordinator_api_host` is required, otherwise the request returns 503. When the port is occupied or the metaserver fails to start, the inference port continues to serve, and the Trigger request of that Worker returns 503. |
| normalize_http_errors | bool | Whether to unify the HTTP error format of the inference interface. For the format, see [HTTP Error Response](../api/README.md#http-error-response). Default value: `true`. The Coordinator must be restarted after changes. |
| **count_tokens_config field** |-|-|
| timeout_seconds | float | Total time limit in seconds from reading the request body to completing forwarding for Anthropic Count Tokens. It must be a finite positive number. Default value: `30.0`. |
| max_inflight | int | Maximum number of concurrent count-forwarding requests processed by each Inference Worker. It must be a positive integer. Default value: `32`. HTTP 429 is returned when the limit is reached. |
| **timeout_config field** |-|-|
| request_timeout | int | Timeout duration of a single HTTP request (seconds). Default value: `30`. |
| connection_timeout | int | Timeout duration for establishing a connection (seconds). Default value: `10`. |
| read_timeout | int | Read operation timeout duration (seconds). Default value: `15`. |
| write_timeout | int | Write operation timeout duration (seconds). Default value: `15`. |
| keep_alive_timeout | int | Connection keep-alive duration; the connection is closed when there is no activity beyond the timeout (seconds). Default value: `60`. |
| engine_client_keepalive_expiry | float | Idle connection expiration time of the HTTP client from the Coordinator to the inference engine (seconds). Default value: `3.0`, which should be less than the keep-alive timeout duration of the inference engine server (vLLM/uvicorn default `5` seconds). |
| **api_key_config field** |-|-|
| enable_api_key | bool | Whether to enable API Key authentication. Options: `true` / `false`. Default value: `false`. |
| valid_keys | array | List of valid API Key strings. Default value: `[]`. |
| header_name | string | Name of the HTTP header that carries the API Key. Default value: `Authorization`. |
| key_prefix | string | Prefix of the Key in the header, such as `Bearer`. Default value: `Bearer`.|
| skip_paths | array | List of paths that do not validate the API Key (such as `/metrics`, `/liveness`, `/docs`, `/v1/metaserver`, etc.), customizable. The code includes `/v1/metaserver` by default (the Decode layerwise callback does not carry a Key). |
| encryption_algorithm | string | Encryption algorithm used for Key validation, such as `PBKDF2_SHA256`. Default value: `PBKDF2_SHA256` |
| **mgmt_api_key_config field** |-|Independent API Key configuration for the management plane, which protects only the instance query, instance refresh, precision alarm status cleanup, and profiling interfaces. Startup, liveness, and readiness probes are not authenticated. The request header is fixed as `X-Motor-Management-Key`.|
| enable_api_key | bool | Whether to enable management-plane API Key authentication. Options: `true` / `false`. Default value: `false`.|
| api_key_file | string | API Key file path. Required when authentication is enabled; the file must contain only one non-empty key line. When the Controller and Coordinator are deployed separately, key files with the same content must be mounted.|
| **rate_limit_config field** |-|For behavior and examples, see [Service Rate Limiting](../features/fault_tolerance/rate_limiting.md).|
| enable_rate_limit | bool | Whether to enable request rate limiting. Options: `true` / `false`. Default value: `false` |
| provider |string|Rate limiting provider. simple uses the built-in token bucket; OLC uses the overload control library (requires additional installation and configuration). Default value: `simple`.|
| max_requests | int | Maximum number of requests allowed within the rate limiting time window. Default value: `1000`. |
| window_size | int | Length of the time window for rate limiting statistics (seconds). Default value: `60`. |
| scope | string | Scope where rate limiting takes effect, such as `global`. Default value: `global`. |
| skip_paths | array | List of paths that do not participate in rate limiting statistics (such as `/liveness`, `/readiness`, `/metrics`), customizable. |
| error_message | string | Prompt text returned to the client when rate limiting is triggered. Default value: `too many requests, please try again later`. |
| error_status_code | int | HTTP status code returned when rate limiting is triggered, usually 4xx (such as 429). Default value: `429`. |
| max_request_body_size | float | Maximum request body size (MB); if exceeded, the request is rejected directly and 413 is returned without consuming rate limiting tokens. `= 0` means no limit. Decimals are supported (for example, `0.5` means 0.5MB, 1MB = 1024\*1024 bytes). Default value: `0` (no limit). |
| olc_config_path |string|Absolute path of the OLC rule configuration directory, or a relative path to the service startup directory. The directory must contain overload-config.properties and olc.json.|
| **standby_config field** |-|-|
| enable_master_standby | bool | Whether to enable Coordinator master/standby. Options: `true` / `false`. Default value: `false`. |
| master_standby_check_interval | int | master/standby role probe interval (seconds). Default value: `5`; at runtime the Coordinator automatically limits it to no more than `2`. |
| master_lock_ttl | int | Lease duration for the master node to hold the lock on ETCD (seconds). Default value: `15`; at runtime the Coordinator automatically limits it to no more than `8` to ensure that master/standby switchover can complete within 30 seconds. |
| master_lock_retry_interval | int | Retry interval for acquiring the lock when contending for master (seconds). Default value: `5`. |
| master_lock_max_failures | int | If consecutive master contention failures exceed this count, give up and switch over. Default value: `3`. |
| master_lock_key | string | Lock path of the master node in ETCD; at runtime the prefix `/coordinator/` is automatically added. Default value: `/master_lock` (actually `/coordinator/master_lock`). |
| **etcd_config field** |-|-|
| etcd_hosts | array[string] | ETCD address list, default value: `["etcd.default.svc.cluster.local"]`. Address and TLS restrictions are the same as those of Controller. For details, see [ETCD Address Configuration](#etcd-addresses). |
| etcd_host | string | Legacy single-address input, converted to a single-element `etcd_hosts`. When both fields are configured, only the same single address is allowed; otherwise an error is reported. |
| etcd_port | int | ETCD port. Default value: 2379. |
| etcd_tls_server_name | string | TLS server identity, default value: `""`. When TLS is enabled with multiple IPs, this must be a DNS SAN name common to all member server certificates; when a single address is used, leave it empty to retain the original verification method. It is not used when TLS is disabled. |
| etcd_timeout | int | ETCD operation timeout duration (seconds). Default value: `5`. |
| etcd_lb_policy | string| ETCD load balancing policy, default value: round_robin.|
| enable_etcd_persistence | bool | Whether to enable ETCD persistence. Options: `true` / `false`. Default value: false. |
| **aigw_model field** |-|This parameter is the centralized configuration of AIGW model metadata, used for the model information returned by interfaces such as /v1/models. In user_config.json it corresponds to the `aigw_model` object under `motor_coordinator_config`; it is null when not used, and its internal configurable items are as follows. At startup, if a complete Prefill/Decode configuration exists, or the `motor_engine_union_config` of PD aggregation exists, it will **only fill fields that are not explicitly configured** (P+D takes precedence over union); in the co-deployment scenario, the missing `p_max_seqlen` and `d_max_seqlen` are both taken from the union's `max_model_len`.|
| id | string | Model ID, consistent with the model name in the OpenAI-compatible interface. When not configured, it is automatically filled from the model_name of Prefill (or the co-deployed union); if explicitly configured, it is retained. |
| object | string | Object type, fixed as `model`. Automatically filled when not configured. |
| owned_by | string | Model ownership identifier, such as `motor`. Automatically filled when not configured. |
| p_max_seqlen | int | Maximum sequence length on the Prefill side (positive integer). When not configured, it is automatically filled from the `engine_config.max_model_len` of Prefill (or the co-deployed union). |
| d_max_seqlen | int | Maximum sequence length on the Decode side (positive integer). When not configured, it is automatically filled from the `engine_config.max_model_len` of Decode (or the co-deployed union). |
| slo_ttft | int | First-token latency SLO (milliseconds), used for scheduling/monitoring. Default value: `1000`. |
| slo_tpot | int | Per-token latency SLO (milliseconds), used for scheduling/monitoring. Default value: `50`. |
| **api_config field** |-|-|
| coordinator_api_host | string | Coordinator API listening address (IP or hostname), default value: `127.0.0.1` (or Env.pod_ip). |
| coordinator_api_dns | string | Coordinator management-plane API domain name, default value: mindie-motor-coordinator-service.mindie-motor.svc.cluster.local. |
| coordinator_api_infer_dns | string | Coordinator data-plane API domain name, default value: mindie-motor-coordinator-service.mindie-motor.svc.cluster.local. |
| coordinator_api_obs_dns | string | Coordinator observability API domain name, default value: mindie-motor-coordinator-service.mindie-motor.svc.cluster.local. |
| coordinator_api_infer_port | int | Inference plane port. Default value: `1025`. |
| coordinator_api_mgmt_port | int | Management plane port. Default value: `1026`. |
| coordinator_obs_port | int | Observability port, carrying observability interfaces such as `/metrics`. Default value: `1027`. |
| **tracer_config field** |-|-|
| endpoint |string|Reporting address of tracing data or the access point of the backend service, empty by default.|
| root_sampling_rate |float|Root sampling rate, the sampling probability of tracing data without a parent Span (that is, the entry point of a request, such as the first entry of an HTTP request). The default value is 1.0, meaning all new root requests are recorded. If set to 0.5, only half of the new requests are recorded and the other half are discarded.|
| remote_parent_sampled |float|Remote parent sampling rate (when the parent Span is sampled), the sampling probability of the current Span when its parent Span comes from another service (remote call) and the remote parent Span has already been sampled. Default value: 1.0, meaning the current call is 100% recorded.|
| remote_parent_not_sampled |float|Remote parent sampling rate (when the parent Span is not sampled), the sampling probability of the current Span when its parent Span comes from another service (remote call) but the remote parent Span has not been sampled. Default value: 1.0, meaning the current call is 100% recorded.|
| local_parent_sampled |float|Local parent sampling rate (when the parent Span is sampled), the sampling probability of the current Span when its parent Span comes from within the same service instance (local call) and the parent Span has already been sampled. Default value: 1.0, meaning the current call is 100% recorded.|
| local_parent_not_sampled |float|Local parent sampling rate (when the parent Span is not sampled), the sampling probability of the current Span when its parent Span comes from within the same service instance (local call) but the parent Span has not been sampled. Default value: 1.0, meaning the current call is 100% recorded.|
| **scheduler_config.kv_conductor_config field** |-|For a complete deployment configuration, it is recommended to configure `kv_conductor_config` at the top level of `user_config.json`. The Coordinator merges it into the runtime path listed in this section when loading. The Deployer still requires an explicit top-level `http_server_port` to enable the service. The legacy `prefill_kv_event_config` retains only some fields for compatibility; see [Automatic Derivation and Compatibility](#automatic-derivation-and-compatibility-of-kv_conductor_config).|
| conductor_service |string|Conductor service IP address or domain name, empty by default.|
| http_server_port |int|HTTP service port of KV Conductor, default value: 13333, value range: [1024,65535].|
| query_encoding |string|Encoding of the Conductor `/query` request, default `msgpack`, valid values are `msgpack` / `json`. The response is decoded according to the server Content-Type, and the request does not automatically downgrade. Upgrade the conductor before upgrading the Coordinator; when a new Coordinator connects to an old conductor that supports only JSON, explicitly set it to `json`. Do not write it under the legacy `prefill_kv_event_config`; this field is not in the legacy configuration migration list.|
| global_hit |bool|Whether to calculate global shared-pool hits (`cpu_global_hit` / `disk_global_hit`) in `/query`. The default is `false`; explicitly set it to `true` when global shared-pool scoring is required. In that case, the Coordinator sends `include_global=true` and the Conductor performs a global walk. When set to `false`, global fields in the response are 0 and the default query does not incur global walk overhead; if any remote weight is set to a positive number at the same time, configuration validation reports an error. Legacy Conductors do not recognize this query field and handle it according to their own behavior.|
| block_size |int|Positive integer, default `128`. It must align with the granularity of the primary attention group KV events; for DeepSeek V4 / mixed KV it is not necessarily equal to the engine `--block-size`, nor fixed at 512. For reference values of common models, see [block_size Reference for Common Models](../features/inference_scheduling/kvcache_affinity.md#model-block-size); for troubleshooting, see [Mixed KV Configuration](../features/inference_scheduling/kvcache_affinity.md#deepseek-v4).|
| endpoint |string|Fallback mode of the HBM event port, empty by default; derived from `kv-events-config.endpoint` of Prefill or Union. Format `tcp://*:<port>`; when registering HBM, the IP is replaced and the DP rank is added.|
| replay_endpoint |string|Engine replay port mode, empty by default; derived from the Prefill or Union event configuration. Format `tcp://*:<port>`; when registering HBM, the IP is replaced and the DP rank is added. Replay is limited by the history buffer and the first instance registration, and does not guarantee automatic recovery for every DP.|
| engine_type |string|Engine type, default value: vLLM.|
| model_path |string|Local tokenizer model directory of the Coordinator, empty by default, and can be derived from the engine model configuration; the central pool registration also uses this value. The registered model name of the P/U DP takes the instance `model_name`.|
| store_backend |string|Empty by default, treated as `Mooncake` during registration; supports `Mooncake` / `MemCache` / `YuanRong`.|
| pool_endpoint |string|ZMQ address of the Mooncake/Memcache central pool, empty by default; `*` is replaced with `KVS_MASTER_SERVICE`.|
| npu_endpoint |string|HBM event port override mode, empty by default; format `tcp://*:<port>`, with the DP rank added to the port. The legacy alias `xpu_endpoint` is used when this item is empty.|
| cpu_endpoint / disk_endpoint |string|YuanRong node-level CPU/Disk event ports, empty by default. Registered by `(IP, model_name)` using the base port without adding the DP rank; explicit configuration is recommended to avoid falling back to the HBM event port.|
| re_register_interval_sec |int|Interval for periodically checking missing registrations (seconds), default `0`; values less than or equal to 0 disable it. Includes supplementary registration of P/U DP and the YuanRong node pool; it is not equivalent to full cache recovery. For details, see [Registration and Recovery](../../../zh/design/kv_conductor.md#registration-lifecycle).|
| **precision_detection_config field** |-|-|
| precision_clear_threshold |int|Under an active precision alarm, a clear is reported after the number of consecutive intervals with no new alarms at each Decode endpoint reaches this value. Default value: 10. The detector switch is `additional_config.runtime_config.detector.<name>.enabled` in the engine, not in this configuration.|
| **port_allocator_config field** |-|-|
| enable |bool|Whether to enable automatic port allocation, default value: true.|
| scan_range |int|Port scanning range, default value: 100.|
| probe_timeout_seconds |float|Probe timeout duration, default value: 0.5.|
| remote_check_timeout_seconds |float|Remote check timeout duration, default value: 1.0.|
| bind_host |string|Bind host address, default value: 0.0.0.0.|
| **request_limit field** |-|This field is not included in config_sample.json, but is commonly used in PD deployment and takes effect after being merged into the runtime configuration.|
| single_node_max_requests | int | Maximum number of concurrent requests allowed on a single node, configured by user_config. |
| max_requests | int | Maximum number of concurrent requests globally in the cluster, configured by user_config. |
| additional_annotations | object | Optional; custom Annotations for the Coordinator workload and its Pod template. |
| additional_labels | object | Optional; custom Labels for the Coordinator workload and its Pod template. |
| image_name | string | Optional; Coordinator container image. If not specified, `motor_deploy_config.image_name` is used. **Takes effect only in Kubernetes deployment**; Docker deployment uniformly uses `motor_deploy_config.image_name`. |

>[!NOTE] Note
>
>**Render Usage Restrictions**
>
>- **Configuration consistency**: Render must use model and frontend processing configs compatible with the inference engine. Deployer inherits common parameters per request processing stage; when manually overriding `render_config.launch_args`, ensure the override is compatible with the inference engine, or precision anomalies or response field parsing errors may occur.
>- **Version requirements**: Ordinary non-streaming Derender requires vLLM ≥ 0.24, and ordinary streaming Derender requires vLLM ≥ 0.27; when using Tool Call or Reasoning, non-streaming requires vLLM ≥ 0.25, and streaming requires vLLM ≥ 0.30. It is recommended that Render and the inference engine use the same vLLM version.
>- **Streaming performance**: The streaming Derender of vLLM 0.30 may cause TPOT degradation in high-concurrency scenarios; performance testing should be performed before deployment based on the actual concurrency and output length. This restriction affects only streaming requests with `enable_token_only_decode=true`; when disabled by default, Decode uses the native OpenAI interface and is not affected.

<a id="scheduler_config-legacy-dynamic-bucket-fields"></a>

### scheduler_config Legacy Dynamic Bucket Fields

The dynamic bucket layout of `scheduler_config` is based on list fields: `dynamic_bucket_boundaries`,
`dynamic_bucket_medians`, `dynamic_bucket_counts`, `dynamic_bucket_length_scales`, and
`dynamic_bucket_load_scales`. The legacy two-bucket scalars can still appear in existing `user_config.json` files;
Coordinator `from_json` migrates them and prints a deprecated warning. List-based configuration is recommended.

If any new list-type field is present, the legacy scalars are ignored (a warning is still printed). Otherwise, they are filled in with defaults and written as follows:

| Legacy Field | Migrated To |
|--------|------|
| `dynamic_bucket_border` | `dynamic_bucket_boundaries=[border]`, default `32768` |
| `dynamic_bucket_short_median` / `dynamic_bucket_long_median` | `dynamic_bucket_medians=[short, long]`, default `[16384, 98304]` |
| `dynamic_bucket_length_scale` | Same value for both buckets in `dynamic_bucket_length_scales`, default `1.0` |
| `dynamic_bucket_load_scale` | Same value for both buckets in `dynamic_bucket_load_scales`, default `4.0` |
| `dynamic_bucket_short_bucket_count` / `dynamic_bucket_long_bucket_count` | `dynamic_bucket_counts=[short, long]`, default `[0, 0]` (equal division) |

`dynamic_bucket_counts` now counts **instances**, not endpoints. When only one side has a legacy count and the other is `0`,
the rule "the specified side has a fixed count and the other side takes the remaining instances" is retained after migration; for example, with 8 instances, a short-bucket count of 2 gives `[2, 6]`,
and a long-bucket count of 2 gives `[6, 2]`. When the instance count is at least 2, the specified count is capped at `N - 1` to keep both buckets non-empty.
When both counts are greater than 0, proportional quotas are calculated from the total instance count, and an empty bucket is supplemented with 1 instance; when both are 0, instances are divided equally.
The legacy median constraints `short > 0` and `long > border` are retained, and the two values do not need to increase; the new list configuration still requires increasing values. For the algorithm and isolation granularity, see [Dynamic Bucket Scheduling](../features/inference_scheduling/dynamic_bucket.md).

## motor_engine_union_config

The `motor_engine_union_config` field is used in the **PD aggregation scenario** to configure instances of the same type of union native engine. Its structure is similar to `motor_engine_prefill_config`/`motor_engine_decode_config`, but it does not distinguish between P/D engine configurations, nor does it require configuring the producer/consumer roles of `kv_transfer_config`. Its configuration example is as follows.

```json
"motor_engine_union_config": {
  "engine_type": "vllm",
  "engine_config": {
    "served_model_name": "qwen3-8B",
    "model": "/mnt/weight/qwen3_8B",
    "gpu_memory_utilization": 0.9,
    "data_parallel_size": 1,
    "tensor_parallel_size": 1,
    "pipeline_parallel_size": 1,
    "data_parallel_rpc_port": 9000,
    "enable_expert_parallel": false,
    "enforce-eager": false,
    "max_model_len": 2048,
    "kv_transfer_config": {
      "kv_connector": "MooncakeConnectorV1",
      "kv_buffer_device": "npu",
      "kv_port": "30001",
      "kv_connector_extra_config": {}
    }
  },
  "motor_nodemanger_config": {
    "api_config": {
      "pod_ip": "127.0.0.1",
      "node_manager_port": 1026
    },
    "endpoint_config": {
      "endpoint_num": 0,
      "base_port": 10000,
      "service_ports": []
    },
    "basic_config": {...
    },
    "snapshot_config": {
      "enable_snapshot": false,
      "snapshot_metadata_path": ""
    },
    "vllm_startup_acceleration_config": {
      "enable_startup_plan": true,
      "enable_graph_reuse": true,
      "cache_root": "/mnt/vllm-cache/union"
    },
    "logging_config": {
      "log_level": "INFO",
      "log_max_line_length": 8192,
      "log_format": "(%(processName)s pid=%(process)d) %(levelname)s %(asctime)s [%(name)s][%(fileinfo)s:%(lineno)d] %(message)s",
      "log_date_format": "%m-%d %H:%M:%S",
      "host_log_dir": "/root/ascend/log",
      "log_rotation_size": 20,
      "log_rotation_count": 10,
      "log_compress": false,
      "log_compress_level": 6,
      "log_max_total_size": 200,
      "log_cleanup_interval": 1800,
      "log_collector_enabled": true,
      "third_party_log_levels": {
        "default": "WARNING"
      }
    },
    "single_container_config": {...
    },
    "fault_tolerance_config": {
      "enable_fault_tolerance": false,
      "poll_interval_sec": 1.0,
      "poll_timeout_sec": 5.0,
      "max_poll_failures": 3
    },
    "port_allocator_config": {
      "enable": true,
      "scan_range": 100,
      "probe_timeout_seconds": 0.5,
      "remote_check_timeout_seconds": 1.0,
      "bind_host": "0.0.0.0"
    }
  },
  "additional_annotations": {
    "motor-component": "union-engine"
  },
  "additional_labels": {
    "motor-component": "union-engine"
  }
}
```

**Table 4** <a id="motor_nodemanger_config"></a>motor_engine_union_config field parameter description

| Configuration Item | Type | Description |
|--------|------|------------------|
| engine_type | string | Engine type, such as `vllm`. |
| additional_annotations | object | Optional; custom Annotations for the Union Engine workload and its Pod template. |
| additional_labels | object | Optional; custom Labels for the Union Engine workload and its Pod template. |
| image_name | string | Optional; Union engine container image. If not specified, `motor_deploy_config.image_name` is used. **Takes effect only in Kubernetes deployment**; Docker deployment uniformly uses `motor_deploy_config.image_name`. |
| **engine_config field** | - | `engine_config` directly maps the native startup parameters of the selected engine; refer to the official parameter documentation of the corresponding vLLM/SGLang version. |
| engine_config.served_model_name | string/array | Optional vLLM service name; when explicitly configured as empty, `engine_config.model` is used. When the field is missing, the legacy `model_config.model_name` compatibility is retained; when the legacy configuration is also not provided, `engine_config.model` is used. |
| **motor_nodemanger_config field** |-|-|
| api_config.pod_ip |string | Pod IP (injected by the environment or deployment). Default value: `127.0.0.1` (or Env.pod_ip). |
| api_config.node_manager_port |int | NodeManager port. Default value: `1026`. |
| endpoint_config.endpoint_num |int | Number of engine endpoints, usually derived from HCCL/parallel configuration. Default value: `0`. |
| endpoint_config.base_port |int | Starting port number of the endpoints. Default value: `10000`. |
| endpoint_config.service_ports |array | List of inference service ports for each endpoint (integer array). Default value: `[]`. |
| endpoint_config.bootstrap_port |int/null | SGLang PD native bootstrap port. Derived from `engine_config.disaggregation_bootstrap_port` (compatible with `disaggregation-bootstrap-port`) in the selected engine configuration; empty for vLLM or when not configured. |
| fault_tolerance_config.enable_fault_tolerance |bool|Whether to explicitly enable engine software fault polling, default value: false.<br>When the engine user config detects the FT switch, it is automatically enabled without explicit configuration.|
| fault_tolerance_config.poll_interval_sec |float|Interval for polling the engine FT status, unit: seconds, default value: 1.0.|
| fault_tolerance_config.poll_timeout_sec |float|HTTP timeout for a single poll, unit: seconds, default value: 5.0.|
| fault_tolerance_config.max_poll_failures |int|Threshold of consecutive polling failures, after which the engine is reported as dead, default value: 3.|
| snapshot_config.enable_snapshot |bool|Master switch for whether to enable the container snapshot feature, default value: false.<br>After it is enabled, users can create snapshot images of instance containers, and instances restored from snapshots can register with the control plane.|
| snapshot_config.snapshot_metadata_path |string|Path of the container snapshot metadata file, which contains the metadata relied upon during container snapshot creation and restoration, empty by default.|
| vllm_startup_acceleration_config.enable_startup_plan |bool|Whether to enable vLLM StartPlan, default value: false. When an existing StartPlan is hit, vLLM skips memory profiling.|
| vllm_startup_acceleration_config.enable_graph_reuse |bool|Whether to enable full graph reuse of the vLLM-Ascend backend, default value: false.|
| vllm_startup_acceleration_config.cache_root |string|Optional absolute path of the vLLM StartPlan and compilation cache. When absent, it inherits `VLLM_CACHE_ROOT`; when that is also absent, the vLLM default directory is used; in production environments, it is recommended to explicitly configure a persistent path.|
| logging_config.log_level | string | Log level, default value: INFO<ul><li>DEBUG</li><li>INFO</li><li>WARNING</li><li>ERROR</li></ul>|
| logging_config.log_max_line_length | int | Maximum length of a single log entry, truncated if exceeded. Default value: 8192. |
| logging_config.log_format | string | Log format template, supports Python logging placeholders. Default value: "(%(processName)s pid=%(process)d) %(levelname)s %(asctime)s \[%(name)s][%(fileinfo)s:%(lineno)d] %(message)s". |
| logging_config.log_date_format | string | Log date format, default value: "%m-%d %H:%M:%S". |
| logging_config.host_log_dir | string | Log storage path, default value: "/root/ascend/log".|
| logging_config.log_rotation_size | int | Log dump file size, default value: 20.|
| logging_config.log_rotation_count | int |Log dump file count, default value: 10.|
| logging_config.log_compress |bool| Whether to enable log compression, default value: false.|
| logging_config.log_compress_level |int|Log compression level, default value: 6.|
| logging_config.log_max_total_size |int|Total log file size, unit: MB, default value: 200.|
| logging_config.log_cleanup_interval |int|Log cleanup interval, unit: seconds, default value: 1800.|
| logging_config.log_collector_enabled |bool|Whether to enable Collector logs, default value: true.|
| logging_config.third_party_log_levels | object | Third-party log level mapping. Keys are third-party logger names; values can be `DEBUG`, `INFO`, `WARNING`, or `ERROR`. `default` sets the level for loggers without an explicit entry. Default: `{"default": "WARNING"}`. Example: `{"default": "WARNING", "httpx": "ERROR"}`. |
| port_allocator_config.enable |bool|Whether to enable automatic port allocation, default value: true.|
| port_allocator_config.scan_range |int|Port scanning range, default value: 100.|
| port_allocator_config.probe_timeout_seconds |float|Probe timeout duration, default value: 0.5.|
| port_allocator_config.remote_check_timeout_seconds |float|Remote detection timeout duration, default value: 1.0.|
| port_allocator_config.bind_host |string|Bind host address, default value: 0.0.0.0.|
| **kv_cache_store_config field** |-|-|
| kv_cache_store_config | object | KV pooling configuration (`enable`/`backend`/`store_mode`/`global_segment_size`/`local_buffer_size`/`store_http_port`/`master_server_address`, and so on). Pooling is not enabled when this field is not configured. For complete fields and default values, see [KV Cache Store README - kv_cache_store_config](../features/inference_scheduling/kv_cache_store/README.md); for the Mooncake `standalone` deployment mode, see [Mooncake Backend Documentation](../features/inference_scheduling/kv_cache_store/mooncake.md#scenario-2-standalone-mode-configuration). |
| kv_cache_store_config.enable_kv_drain_on_scale_in | bool | Attempt migration before active scale-in. Default value: false. When enabled together with the global migration switch, the backend must be `memcache` and `local_service_mode` must be explicitly set to `standalone`. The engine workload must be regenerated and applied after changes. For supported deployment methods, see [KV Cache Store Migration](../features/inference_scheduling/kv_cache_store/kv_migration.md). |
| kv_cache_store_config.drain_api_url | string | Optional. MetaService drain management address, default `http://<kv-store Service>:<metrics_port>`. Default `metrics_port`: 50090. |

## motor_engine_prefill_config/motor_engine_decode_config

The `motor_engine_prefill_config` and `motor_engine_decode_config` fields are used in the **PD disaggregated deployment scenario**, and these two fields configure the Prefill and Decode engines respectively. The two have the same structure, and both require specifying `engine_type` and `engine_config`; `health_check_config` is used to configure the native `/health` timeout and the model loading startup window. A configuration example is as follows.

DP domain scale-in does not add a Motor feature switch in the P/D configuration. If you want instances on one side to have scale-in capability, you only need to enable vLLM native FT in the
`engine_config` on that side and configure the actually required capabilities such as external-lb, MC2 Mask, and EP/EPLB;
Prefill and Decode generate capability snapshots separately and pass FtGate independently, and it is not required that both sides be enabled at the same time. The top-level
`fault_tolerance_config.enable_fault_tolerance` of P/D is only the NodeManager engine status polling switch. It is automatically enabled when
`engine_config.enable_fault_tolerance=true` is detected, so users do not need to configure it repeatedly.

Token re-push is controlled by the Motor first-round recovery command: enable
`enable_fault_tolerance` in `motor_engine_prefill_config.engine_config` and
`motor_engine_decode_config.engine_config`, enable
`enable_fault_tolerance`, and configure `cpu_distributed_timeout_seconds` and
`additional-config.npu_op_timeout_seconds`; the first-round `retry` omits `abort`, so the engine retains and recomputes in-flight requests.
The engine `fault_tolerance_config.engine_recovery_timeout_sec` is automatically injected by Motor according to the fast recovery budget, so no manual configuration is needed;
the current matching engine does not support `request_failure_policy`, so do not configure it. For a complete example, see [Fast Recovery User Guide](../features/fault_tolerance/fast_recovery.md).

```json
"motor_engine_prefill_config": {
  "engine_type": "vllm",
  "engine_config": {
    "served_model_name": "qwen3-8B",
    "model": "/mnt/weight/qwen3_8B",
    "gpu_memory_utilization": 0.9,
    "data_parallel_size": 1,
    "tensor_parallel_size": 1,
    "pipeline_parallel_size": 1,
    "data_parallel_rpc_port": 9000,
    "enable_expert_parallel": false,
    "enforce-eager": false,
    "enable_fault_tolerance": true,
    "max_model_len": 2048,
    "kv_transfer_config": {
      "kv_connector": "MooncakeConnectorV1",
      "kv_buffer_device": "npu",
      "kv_role": "kv_consumer",
      "kv_port": "30001",
      "engine_id": "0",
      "kv_connector_extra_config": {}
    }
  },
  "motor_nodemanger_config": {
    "api_config": {
      "pod_ip": "127.0.0.1",
      "node_manager_port": 1026
    },
    "endpoint_config": {
      "endpoint_num": 0,
      "base_port": 10000,
      "service_ports": []
    },
    "basic_config": {...
    },
    "snapshot_config": {
      "enable_snapshot": false,
      "snapshot_metadata_path": ""
    },
    "vllm_startup_acceleration_config": {
      "enable_startup_plan": true,
      "enable_graph_reuse": true,
      "cache_root": "/mnt/vllm-cache/prefill"
    },
    "logging_config": {
      "log_level": "INFO",
      "log_max_line_length": 8192,
      "log_format": "(%(processName)s pid=%(process)d) %(levelname)s %(asctime)s [%(name)s][%(fileinfo)s:%(lineno)d] %(message)s",
      "log_date_format": "%m-%d %H:%M:%S",
      "host_log_dir": "/root/ascend/log",
      "log_rotation_size": 20,
      "log_rotation_count": 10,
      "log_compress": false,
      "log_compress_level": 6,
      "log_max_total_size": 200,
      "log_cleanup_interval": 1800,
      "log_collector_enabled": true,
      "third_party_log_levels": {
        "default": "WARNING"
      }
    },
    "single_container_config": {...
    },
    "fault_tolerance_config": {
      "enable_fault_tolerance": true,
      "poll_interval_sec": 1.0,
      "poll_timeout_sec": 5.0,
      "max_poll_failures": 3
    },
    "port_allocator_config": {
      "enable": true,
      "scan_range": 100,
      "probe_timeout_seconds": 0.5,
      "remote_check_timeout_seconds": 1.0,
      "bind_host": "0.0.0.0"
    }
  },
  "additional_annotations": {
    "motor-component": "prefill-engine"
  },
  "additional_labels": {
    "motor-component": "prefill-engine"
  }
},
"motor_engine_decode_config": {
  "engine_type": "vllm",
  "engine_config": {
    "served_model_name": "qwen3-8B",
    "model": "/mnt/weight/qwen3_8B",
    "gpu_memory_utilization": 0.9,
    "data_parallel_size": 1,
    "tensor_parallel_size": 1,
    "pipeline_parallel_size": 1,
    "data_parallel_rpc_port": 9000,
    "enable_expert_parallel": false,
    "enforce-eager": false,
    "enable_fault_tolerance": true,
    "max_model_len": 2048,
    "kv_transfer_config": {
      "kv_connector": "MooncakeConnectorV1",
      "kv_buffer_device": "npu",
      "kv_role": "kv_producer",
      "kv_port": "30001",
      "engine_id": "0",
      "kv_connector_extra_config": {}
    }
  },
  "motor_nodemanger_config": {
    "api_config": {
      "pod_ip": "127.0.0.1",
      "node_manager_port": 1026
    },
    "endpoint_config": {
      "endpoint_num": 0,
      "base_port": 10000,
      "service_ports": []
    },
    "basic_config": {...
    },
    "snapshot_config": {
      "enable_snapshot": false,
      "snapshot_metadata_path": ""
    },
    "vllm_startup_acceleration_config": {
      "enable_startup_plan": true,
      "enable_graph_reuse": true,
      "cache_root": "/mnt/vllm-cache/decode"
    },
    "logging_config": {
      "log_level": "INFO",
      "log_max_line_length": 8192,
      "log_format": "(%(processName)s pid=%(process)d) %(levelname)s %(asctime)s [%(name)s][%(fileinfo)s:%(lineno)d] %(message)s",
      "log_date_format": "%m-%d %H:%M:%S",
      "host_log_dir": "/root/ascend/log",
      "log_rotation_size": 20,
      "log_rotation_count": 10,
      "log_compress": false,
      "log_compress_level": 6,
      "log_max_total_size": 200,
      "log_cleanup_interval": 1800,
      "log_collector_enabled": true,
      "third_party_log_levels": {
        "default": "WARNING"
      }
    },
    "single_container_config": {...
    },
    "fault_tolerance_config": {
      "enable_fault_tolerance": true,
      "poll_interval_sec": 1.0,
      "poll_timeout_sec": 5.0,
      "max_poll_failures": 3
    },
    "port_allocator_config": {
      "enable": true,
      "scan_range": 100,
      "probe_timeout_seconds": 0.5,
      "remote_check_timeout_seconds": 1.0,
      "bind_host": "0.0.0.0"
    }
  },
  "additional_annotations": {
    "motor-component": "decode-engine"
  },
  "additional_labels": {
    "motor-component": "decode-engine"
  }
}

```

**Table 5** motor_engine_prefill_config/motor_engine_decode_config field parameter description

| Configuration Item | Type | Description |
|--------|------|------------------|
| engine_type | string | Engine type, such as `vllm`. |
| additional_annotations | object | Optional; custom Annotations for the Prefill/Decode Engine workload and its Pod template. |
| additional_labels | object | Optional; custom Labels for the Prefill/Decode Engine workload and its Pod template. |
| image_name | string | Optional; Prefill/Decode engine container image. If not filled in, `motor_deploy_config.image_name` is used. **Takes effect only in Kubernetes deployment**; Docker deployment uniformly uses `motor_deploy_config.image_name`. |
| npu_chip_name | string | Only for `motor_engine_prefill_config`. Optional; when filled in, `huawei.com/npu.chip.name` is added to the Prefill `nodeSelector`, for example, `Ascend950PR`. If not filled in, this entry is not added. **Takes effect only in Kubernetes deployment**, and does not take effect in Docker deployment (Docker has no scheduler, and containers are manually assigned according to the machine form; see [Host Deployment: PD Disaggregation](../deployment/docker/host/pd_disaggregation_deployment.md)). See [PD Disaggregated Service Deployment](../deployment/README.md#k8s-pd-disaggregation). |
| npu_chip_name | string | Only for `motor_engine_decode_config`. Optional; when filled in, `huawei.com/npu.chip.name` is added to the Decode `nodeSelector`, for example, `Ascend950DT`. If not filled in, this entry is not added. **Takes effect only in Kubernetes deployment**, and does not take effect in Docker deployment. |
| **engine_config field** | - | `engine_config` directly maps the native startup parameters of the selected engine; refer to the official parameter documentation of the corresponding vLLM/SGLang version. |
| engine_config.served_model_name | string/array | Optional vLLM service name; when explicitly configured as empty, `engine_config.model` is used. When the field is missing, the legacy `model_config.model_name` compatibility is retained; when the legacy configuration is also not provided, `engine_config.model` is used. |
| **motor_nodemanger_config field** |-|-|
| api_config.pod_ip |string | Pod IP (injected by the environment or deployment). Default value: `127.0.0.1` (or Env.pod_ip). |
| api_config.node_manager_port |int | NodeManager port. Default value: `1026`. |
| endpoint_config.endpoint_num |int | Number of engine endpoints, usually derived from HCCL/parallel configuration. Default value: `0`. |
| endpoint_config.base_port |int | Starting port number of the endpoints. Default value: `10000`. |
| endpoint_config.service_ports |array | List of inference service ports for each endpoint (integer array). Default value: `[]`. |
| endpoint_config.bootstrap_port |int/null | SGLang PD native bootstrap port. Derived from `engine_config.disaggregation_bootstrap_port` (compatible with `disaggregation-bootstrap-port`) in the selected engine configuration; empty for vLLM or when not configured. |
| fault_tolerance_config.enable_fault_tolerance |bool|Whether to explicitly enable engine software fault polling, default value: false.<br>It is automatically enabled when the engine user config detects the FT switch, and no explicit configuration is required.|
| fault_tolerance_config.poll_interval_sec |float|Time interval for polling the engine FT status, unit: seconds, default value: 1.0.|
| fault_tolerance_config.poll_timeout_sec |float|HTTP timeout for a single poll, unit: seconds, default value: 5.0.|
| fault_tolerance_config.max_poll_failures |int|Threshold of consecutive polling failures, after which it is reported as dead, default value: 3.|
| snapshot_config.enable_snapshot |bool|Master switch for whether to enable the container snapshot feature, default value: false.<br>After it is enabled, users can create snapshot images for instance containers, and instances restored from snapshots are supported to register with the control plane.|
| snapshot_config.snapshot_metadata_path |string|Path of the container snapshot metadata file, which contains the metadata relied upon during container snapshot creation and restoration, empty by default.|
| vllm_startup_acceleration_config.enable_startup_plan |bool|Whether to enable vLLM StartPlan, default value: false. When an existing StartPlan is hit, vLLM skips memory profiling.|
| vllm_startup_acceleration_config.enable_graph_reuse |bool|Whether to enable full graph reuse of the vLLM-Ascend backend, default value: false.|
| vllm_startup_acceleration_config.cache_root |string|Optional absolute path of the vLLM StartPlan and compilation cache. When absent, `VLLM_CACHE_ROOT` is inherited; when that is also absent, the vLLM default directory is used; in production environments, it is recommended to explicitly configure a persistent path.|
| logging_config.log_level | string | Log level, default value: INFO<ul><li>DEBUG</li><li>INFO</li><li>WARNING</li><li>ERROR</li></ul>|
| logging_config.log_max_line_length | int | Maximum length of a single log entry, truncate if exceeded. Default value: 8192. |
| logging_config.log_format | string | Log format template, supports Python logging placeholders. Default value: "(%(processName)s pid=%(process)d) %(levelname)s %(asctime)s \[%(name)s][%(fileinfo)s:%(lineno)d] %(message)s". |
| logging_config.log_date_format | string | Log date format, default value: "%m-%d %H:%M:%S". |
| logging_config.host_log_dir | string | Log storage path, default value: "/root/ascend/log".|
| logging_config.log_rotation_size | int | Log dump file size, default value: 20.|
| logging_config.log_rotation_count | int |Log dump file count, default value: 10.|
| logging_config.log_compress |bool| Whether to enable log compression, default value: false.|
| logging_config.log_compress_level |int|Log compression level, default value: 6.|
| logging_config.log_max_total_size |int|Total log file size, unit: MB, default value: 200.|
| logging_config.log_cleanup_interval |int|Log cleanup interval, unit: seconds, default value: 1800.|
| logging_config.log_collector_enabled |bool|Whether to enable Collector logs, default value: true.|
| logging_config.third_party_log_levels | object | Third-party log level mapping. Keys are third-party logger names; values can be `DEBUG`, `INFO`, `WARNING`, or `ERROR`. `default` sets the level for loggers without an explicit entry. Default: `{"default": "WARNING"}`. Example: `{"default": "WARNING", "httpx": "ERROR"}`. |
| port_allocator_config.enable |bool|Whether to enable automatic port allocation, default value: true.|
| port_allocator_config.scan_range |int|Port scanning range, default value: 100.|
| port_allocator_config.probe_timeout_seconds |float|Probe timeout duration, default value: 0.5.|
| port_allocator_config.remote_check_timeout_seconds |float|Remote detection timeout duration, default value: 1.0.|
| port_allocator_config.bind_host |string|Bind host address, default value: 0.0.0.0.|
| **kv_cache_store_config field** |-|-|
| kv_cache_store_config | object | KV pooling configuration (`enable`/`backend`/`store_mode`/`global_segment_size`/`local_buffer_size`/`store_http_port`/`master_server_address`, and so on). Pooling is not enabled when this field is not configured. For complete fields and default values, see [KV Cache Store README - kv_cache_store_config](../features/inference_scheduling/kv_cache_store/README.md); for the Mooncake `standalone` deployment mode, see [Mooncake Backend Documentation](../features/inference_scheduling/kv_cache_store/mooncake.md#scenario-2-standalone-mode-configuration). |
| kv_cache_store_config.enable_kv_drain_on_scale_in | bool | Attempt migration before active scale-in. Default value: false. When enabled together with the global migration switch, the backend must be `memcache` and `local_service_mode` must be explicitly set to `standalone`. The engine workload must be regenerated and applied after changes. For supported deployment methods, see [KV Cache Store Migration](../features/inference_scheduling/kv_cache_store/kv_migration.md). |
| kv_cache_store_config.drain_api_url | string | Optional. MetaService drain management address, default `http://<kv-store Service>:<metrics_port>`. Default `metrics_port`: 50090. |

In PD mode, P and D **each independently configure** "health_check_config"; when not configured, the code default values are used.

### vLLM Startup Acceleration

`vllm_startup_acceleration_config` applies only to engine configurations where `engine_type` is `vllm`.

- `enable_startup_plan=true`: Enables vLLM StartPlan. After a profile is matched and passes the security check, memory profiling is skipped.
- `enable_startup_plan=false`: Does not generate or load a StartPlan.
- `enable_startup_plan=true` requires that the corresponding vLLM/vLLM-Ascend version has already integrated StartPlan; Motor does not modify the runtime source code.
- `enable_graph_reuse=true`: Enables full graph reuse in the vLLM-Ascend backend, and uses this configuration as the authoritative setting: `enable_npugraph_ex=true`, `enforce_eager=false`, and the role-specific `cudagraph_mode`.
- `enable_graph_reuse=false`: Disables full graph reuse in the vLLM-Ascend backend, without forcibly disabling normal graph capture or AOT caching.
- `cache_root`: The vLLM cache root directory, used to store StartPlan, AOT, and backend compiled graph caches. In PD disaggregation scenarios, it is recommended to configure separate persistent directories, readable and writable by the vLLM process, for Prefill and Decode respectively.

### dispatch_profile

When `engine_config.kv_transfer_config.kv_connector` is not in the built-in recognition allowlist, the P/D collaboration semantics can be explicitly declared at the top level of `motor_engine_prefill_config` / `motor_engine_decode_config`. NodeManager derives compatibility metadata based on this field and validates its semantics when constructing the native vLLM startup command.

| Configuration Item | Type | Description |
|--------|------|------|
| dispatch_profile | string | Optional values are `handoff` or `trigger`. Native vLLM P/D accepts both: `handoff` means handing over to Decode after Prefill completes; `trigger` means Decode starts first and triggers Prefill through the Worker metaserver (`MooncakeLayerwiseConnector` is automatically inferred as `trigger`). SGLang uses its own bootstrap protocol. The Prefill and Decode ends should remain consistent. |

>[!NOTE] Note
> `dispatch_profile` is written at the top level of `motor_engine_*_config`, not inside `engine_config`. `dispatch_capabilities` is an internal compatibility field and does not support direct user input.

### health_check_config

Optional virtual inference health probe configuration, located in the `motor_engine_prefill_config` / `motor_engine_decode_config` module. It is disabled by default. For the mechanism description, see [Virtual Inference Health Probe](../features/fault_tolerance/sim_inference.md).

**Table 7** health_check_config field parameter description

| Configuration Item | Type | Description |
|--------|------|------|
| enable_virtual_inference | bool | Switch for Motor active virtual inference, default value: false. When set to `true`, periodic virtual inference starts after the inference-plane `/health` becomes READY for the first time. It takes effect only for DP rank 0 of vLLM and non-headless endpoints; setting it to `false` does not disable the SGLang native generative `GET /health`. It can be enabled only when the final engine environment has `ASCEND_GLOBAL_LOG_LEVEL=3` (ERROR by default when not configured). |
| npu_usage_threshold | int | AI Cube utilization threshold (%), default value: 3. Used only by vLLM Motor virtual inference, and must satisfy `0 < npu_usage_threshold <= 100`. |
| max_failure_count | int | Maximum number of consecutive virtual inference failures, default value: 6. Used only by vLLM Motor virtual inference; after the threshold is reached, the endpoint is degraded to ABNORMAL, but process restart is not triggered. |
| virtual_inference_timeout | float | Timeout for periodic active virtual inference requests (seconds), default value: 5.0, must be a positive number. Takes effect only for vLLM Motor virtual inference. |
| virtual_inference_warmup_timeout | float | Timeout for the first active virtual inference request (seconds), default value: 300.0, must be a positive number. Takes effect only for vLLM Motor virtual inference. |
| health_collector_timeout | int | Probe timeout for the inference-plane `GET /health` (seconds), default value: 5. Used by both vLLM and SGLang heartbeats. |
| health_collector_timeout_retry_attempts | int | Maximum number of attempts after a single `GET /health` timeout (including the first request), default value: 3; retries only on timeout. |
| startup_timeout | int | Startup window for native engine model loading (seconds), default value: 1800. Within the window, connection failures remain STARTING and the instance is not determined to be abnormal. |

## Other Parameter Descriptions

### motor_engine_union_env Field

In the PD aggregation scenario, the environment variables of the union native engine are configured in `motor_engine_union_env` of `env.json`. For an example, see `model_configs/vllm/pd_hybrid/env.json`.

**Configuration example**:

```json
"motor_engine_union_env": {
  "HCCL_BUFFSIZE": 200,
  "PYTORCH_NPU_ALLOC_CONF": "expandable_segments:True",
  "HCCL_OP_EXPANSION_MODE": "AIV",
  "OMP_PROC_BIND": "false",
  "OMP_NUM_THREADS": 100,
  "ASCEND_BUFFER_POOL": "0:0"
}
```

**Table 8** `motor_engine_union_env` field parameter description

| Configuration Item | Description |
|--------|------|
| motor_common_env | Environment variables shared by all components, such as the CANN installation path and the log root directory. |
| motor_engine_union_env | NPU, HCCL, OMP, and other environment variables of the PD hybrid union instance, which can be tuned by hardware model and model type. |

`motor_common_env.MOTOR_LOG_ROOT_PATH` is the common root in the container for native logs, diagnostic files, and caches managed by Motor. The default is `/root/ascend/log`; for directory rules and persistence boundaries, see [Log and Diagnostic File Directories](../maintenance/log_directory.md).

<a id="prefill_kv_event_config-automatic-derivation"></a>

### Automatic Derivation and Compatibility of kv_conductor_config

The runtime entry of the Coordinator is `motor_coordinator_config.scheduler_config.kv_conductor_config`. For a complete deployment configuration, it is recommended to configure `kv_conductor_config` at the top level of `user_config.json`, which is merged by the loader. The Deployer reads only the top-level configuration to determine whether the conductor service is enabled and its service port; the nested configuration cannot replace it.

It is recommended to write the same field in only one place. Currently, values are filled in the order of nested configuration → top-level configuration → legacy fields → engine derivation; existing non-empty and non-zero values are retained, while empty values or 0 are filled in by subsequent sources. Cross-layer duplicate configuration should not be relied upon to express override relationships. The legacy `prefill_kv_event_config` migration covers only `conductor_service`, `http_server_port`, `engine_type`, `model_path`, `block_size`, `endpoint`, `replay_endpoint`, and `re_register_interval_sec`, and does not include newly added fields such as `query_encoding` and media ports.

The Coordinator automatically identifies the P/D disaggregation or union aggregation topology based on the instance role, and selects the vLLM handoff or SGLang bootstrap Adapter according to `engine_type`. For details on the vLLM Connector allowlist, the rule that `MultiConnector` takes `connectors[0]`, and the fail-closed handling of unknown Connectors at startup, see [PD disaggregation feature description](../../../zh/design/pd_disaggregation.md) and [PD disaggregated deployment](../deployment/README.md#k8s-pd-disaggregation).

**Table 9** Automatic derivation sources of  `kv_conductor_config`

| Source | Description |
|------|------|
| PD disaggregation | Reads `motor_engine_prefill_config` first; the event configuration provides `endpoint` / `replay_endpoint`, and the model configuration provides `model_path`. |
| PD aggregation | When there is no Prefill section, reads `motor_engine_union_config`; the derived fields are the same. It is not derived from the Decode section. |
| block_size | When not explicitly configured, derived from the `block-size` of the selected engine section, defaulting to `128`; for mixed KV, the actual event granularity of the primary group must be verified and explicitly overridden. |
| kv_conductor_config | The top-level field is merged into `scheduler_config.kv_conductor_config`; the HTTP port defaults to `13333`, and the deployment enablement condition still requires explicit configuration. |
