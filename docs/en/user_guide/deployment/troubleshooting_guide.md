# Deployment Failure Troubleshooting Guide

## Deployment Failure Case Overview

Locate the root cause of a problem quickly by the deployment failure symptom, and then fix the problem according to the corresponding solution.

<table>
  <thead>
    <tr>
      <th>Category</th>
      <th>No.</th>
      <th>Failure Symptom</th>
      <th>Deployment Scenario</th>
      <th>Deployment Failure Problem</th>
      <th>Solution</th>
    </tr>
  </thead>
  <tbody>
    <tr>
      <td rowspan="4">Deployer phase</td>
      <td>1</td>
      <td>The Deployer is interrupted when creating the ConfigMap, reporting <code>namespaces "mindie-motor" not found</code></td>
      <td>Kubernetes resource delivery</td>
      <td><strong><a href="#deployer-namespace-not-created">namespace not created</a></strong></td>
      <td>Create the namespace, and ensure that job_id is the same as it</td>
    </tr>
    <tr>
      <td>2</td>
      <td>The Controller, Coordinator, or engine Pod is <code>0/1 ImagePullBackOff</code>, and the container cannot be started</td>
      <td>Kubernetes image pulling</td>
      <td><strong><a href="#deployer-missing-mindie-image">Missing MindIE image</a></strong></td>
      <td>Prepare the same image on all nodes that may be scheduled</td>
    </tr>
    <tr>
      <td>3</td>
      <td>The engine Pod stays <code>0/1 Pending</code> for a long time, with no node or IP assigned, and the Motor process has not run yet; resources and events need to be further checked</td>
      <td>Kubernetes engine Pod scheduling</td>
      <td><strong><a href="#deployer-insufficient-resources">Insufficient resources</a></strong></td>
      <td>Check the NPU usage, disk space, and the network, K8s, and MindCluster statuses</td>
    </tr>
    <tr>
      <td>4</td>
      <td>The engine Pod is <code>0/1 Pending</code>; the <code>describe pod</code> events clearly indicate <code>didn't match Pod's node affinity/selector</code></td>
      <td>Kubernetes specified-node deployment</td>
      <td><strong><a href="#deployer-node-selector-mismatch">nodeSelector scheduling failure</a></strong></td>
      <td>Align the node selectors with the node labels</td>
    </tr>
    <tr>
      <td rowspan="6">Control-plane startup and registration phase</td>
      <td>1</td>
      <td>The Controller Pod is <code>0/1 CrashLoopBackOff</code>, the logs report the configuration validation error <code>controller_api_port must be in range 1-65535</code>; other Pods can run normally</td>
      <td>Kubernetes control-plane startup</td>
      <td><strong><a href="#control-plane-controller-startup">Controller startup failure</a></strong></td>
      <td>Change to a valid port (1026 by default) and deploy again</td>
    </tr>
    <tr>
      <td>2</td>
      <td>The Coordinator Pod is <code>0/1 CrashLoopBackOff</code>, and the logs report <code>coordinator_api_infer_port must be in range 1-65535</code></td>
      <td>Kubernetes control-plane startup</td>
      <td><strong><a href="#control-plane-coordinator-startup">Coordinator startup failure</a></strong></td>
      <td>Change to a valid port (1025 by default) and deploy again</td>
    </tr>
    <tr>
      <td>3</td>
      <td>The Pod can show <code>1/1 Running</code>, but the NodeManager logs show <code>Device Count: 0</code> and <code>Endpoint Count: 0</code>, vLLM is not started, and inference returns <code>Service is not available</code></td>
      <td>Large EP / multi-endpoint; this document uses the 1P1D configuration with single-card TP=2 as an example</td>
      <td><strong><a href="#control-plane-endpoint-readiness">readiness failure in the large EP / multi-endpoint scenario</a></strong></td>
      <td>Align the parallel configuration with the number of available cards; in the example, change TP to 1</td>
    </tr>
    <tr>
      <td>4</td>
      <td>The Prefill (P) instance repeatedly exits or is rebuilt while the Decode (D) instance is normal; the P logs report an invalid log_level, and inference keeps returning HTTP 503 / <code>Service is not available</code></td>
      <td>Kubernetes PD disaggregation (P-side abnormality only)</td>
      <td><strong><a href="#control-plane-prefill-readiness">Readiness / liveness probes stay false, with continuous 503 responses</a></strong></td>
      <td>Change the log_level of Prefill to INFO, or delete the configuration and deploy again</td>
    </tr>
    <tr>
      <td>5</td>
      <td>The engine Pod repeatedly exits or restarts while the Controller and Coordinator can run normally; the NodeManager logs report <code>log_level must be one of: DEBUG, INFO, WARNING, ERROR</code></td>
      <td>Kubernetes engine Pod startup</td>
      <td><strong><a href="#control-plane-node-manager-startup">NodeManager startup failure</a></strong></td>
      <td>Change to a valid log level (INFO by default), or delete the configuration and deploy again</td>
    </tr>
    <tr>
      <td>6</td>
      <td>All Pods can show <code>1/1 Running</code>, but the deployment keeps waiting for the engine to be ready (the example stops at 10%), and inference returns HTTP 503 / <code>Service is not available</code></td>
      <td>Kubernetes PD disaggregation (registering with the Controller)</td>
      <td><strong><a href="#control-plane-controller-registration">Registration with the Controller failed</a></strong></td>
      <td>Delete the incorrect configuration, or change it to the actual Controller Service name and deploy again</td>
    </tr>
    <tr>
      <td rowspan="2">Inference engine phase</td>
      <td>1</td>
      <td>When the A5 inference container starts, the UB library fails to be loaded, possibly with <code>GLIBC_x.y not found</code></td>
      <td>A5 container deployment</td>
      <td><strong><a href="#inference-engine-a5-ub-library">UB library loading failure in the A5 container</a></strong></td>
      <td>Adjust the host environment, or disable automatic mounting of the UB dependency and install the matching dependency in the container</td>
    </tr>
    <tr>
      <td>2</td>
      <td>The vLLM logs report weight-path-related <code>HFValidationError</code> / <code>OSError</code> and startup fails; subsequently, the NodeManager fails to connect to the engine port and exits</td>
      <td>Kubernetes inference engine weight loading</td>
      <td><strong><a href="#inference-engine-invalid-model-path">user_config category: incorrect weight path</a></strong></td>
      <td>Change model of prefill / decode to the actual weight directory</td>
    </tr>
  </tbody>
</table>

## Deployment Components and Links

Motor has four components in total:

- **Deployer**: the Kubernetes-based deployment script tool, which reads `user_config`, generates YAML, and runs `kubectl apply` for delivery. Environment-type problems such as namespace / image / Pending / network / NPU / disk / MindCluster all fall into this phase.
- **Controller**: the cluster control plane. After the NodeManager registers, it assembles P/D instances and delivers identities (StartCmd), and then collects heartbeats and performs fault isolation.
- **Coordinator**: the inference request entry and scheduling. A successful deployment is determined by inference requests succeeding with curl, not by the Pod status code.
- **NodeManager**: the node agent in each engine Pod. It registers with the Controller, receives identities, directly starts the local vLLM process, and reports health.

The inference engine is **vLLM**, and **vLLM-Ascend** is the plugin that enables vLLM to run on Ascend NPUs. The Engine Server has been deprecated; the current mode is native startup: the NodeManager directly runs `vllm serve`, without an Engine Server process in between.

Deployment link: Deployer → K8s Pod → Controller / Coordinator / NodeManager → vLLM (including loading weights into device memory).

During locating, compare these symptoms by phase: K8s Pod, K8s Node, deployment interface, showlog, device memory.

## Deployment Success Example

**A successful deployment (that is, the service is ready) is determined by inference requests succeeding with curl.** The Pod status code `1/1` is not representative: the engine has no readiness probe, and the Coordinator `/readiness` may still return HTTP 200 when there is no instance.

The following is the information you can see after a successful deployment. All Pod status codes being 1/1 is only a common accompanying phenomenon, not a criterion.

```bash
[root@node-1 user]# kubectl get pods -A -owide | grep mindie-motor
mindie-motor              mindie-motor-controller-7f4665d8dd-xxxxx    1/1     Running            0              9m41s   192.168.1.10    node-1                  <none>           <none>
mindie-motor              mindie-motor-coordinator-5d49bd65fd-xxxxx   1/1     Running            0              9m40s   192.168.1.11    node-2                  <none>           <none>
mindie-motor              vllm-d0-7cddfd5f6d-xxxxx                    1/1     Running            0              9m40s   192.168.1.12    node-3                  <none>           <none>
mindie-motor              vllm-p0-8bb7795-xxxxx                       1/1     Running            0              9m40s   192.168.1.14    node-3                  <none>           <none>
```

The deployment interface prints the following:

```output
2026-08-26 16:39:38,832 - INFO - all deploy end.
2026-08-26 16:39:38,832 - INFO - Deploy complete.
━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━
  Waiting for pod running: [3/3]
━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━
[vllm-d0-7cddfd5f6d-xxxxx], line:[349], err:[0][_____]: 100%|███████████████████████████████████████████████████████| 100/100 [03:39<00:00]
[vllm-p0-8bb7795-xxxxx], line:[310], err:[0][_____]: 100%|██████████████████████████████████████████████████████████████| 100/100 [03:39<00:00]
```

The NPU device memory loading is complete:

```output
+===========================+===============+======================================================================+
+---------------------------+---------------+----------------------------------------------------------------------+
| NPU     Chip              | Process id    | Process name       | Process memory(MB)    | Process id in container |
+===========================+===============+======================================================================+
| 0       0                 | 10001         | VLLMWorker_TP      | 56574                 | NA                      |
+===========================+===============+======================================================================+
| 1       0                 | 10002         | VLLMWorker_TP      | 56574                 | NA                      |
+===========================+===============+======================================================================+
```

The Coordinator log in showlog prints:

```output
(SchedulerServer pid=142) INFO 08-26 16:43:46 [domain][instance_manager.py:357] Refresh instances done: E=0, P=1, D=2, U=0
```

The inference request succeeds with curl (success criterion):

```bash
[root@node-1]# curl http://192.168.1.1:31015/v1/completions -H "Content-Type: application/json" -d '{"model":"qwen","prompt":"who are you?","max_tokens":32}'
```

```output
{"id":"cmpl-xxxxxxxxxxxxxxxx","object":"text_completion","created":1787744836,"model":"qwen","choices":[{"index":0,"text":" I am a large language model created by Alibaba Cloud. I am called Qwen. How can I assist you today?","logprobs":null,"finish_reason":"stop","stop_reason":151643,"prompt_logprobs":null,"routed_experts":null}],"service_tier":null,"system_fingerprint":"vllm-0.23.0-xxxxxxxx","usage":{"prompt_tokens":4,"total_tokens":29,"completion_tokens":25,"prompt_tokens_details":{"cached_tokens":0}},"kv_transfer_params":null}
```

## Deployer Phase Deployment Failures

<a id="deployer-namespace-not-created"></a>

### namespace not created

**Symptom**

The deployment interface prints:

```output
2026-08-26 19:52:45,447 - INFO - [NodePort] summary: infer=30105 coordinator_obs=30106 controller_obs=30104
Traceback (most recent call last):
  File "/mnt/user/motor_deploy/deployer/deploy.py", line 489, in <module>
    main()
  File "/mnt/user/motor_deploy/deployer/deploy.py", line 479, in main
    deploy_services(user_config, env_config_path, dry_run=args.dry_run, auto_log_collect=args.auto_log_collect)
  File "/mnt/user/motor_deploy/deployer/deploy.py", line 251, in deploy_services
    deploy_services_multi_yaml(paths, user_config, dry_run=dry_run)
  File "/mnt/user/motor_deploy/deployer/deploy.py", line 183, in deploy_services_multi_yaml
    exec_all_kubectl_multi(deploy_config, None, C.DEPLOY_MODE_MULTI_DEPLOYMENT_YAML, user_config=user_config)
  File "/mnt/user/motor_deploy/deployer/lib/generator/k8s_utils.py", line 582, in exec_all_kubectl_multi
    create_motor_config_configmap(job_id, user_config=user_config, effective_deploy_mode=deploy_mode_arg)
  File "/mnt/user/motor_deploy/deployer/lib/generator/k8s_utils.py", line 533, in create_motor_config_configmap
    apply_configmap(
  File "/mnt/user/motor_deploy/deployer/lib/generator/k8s_utils.py", line 404, in apply_configmap
    pipe_kubectl(create_cmd)
  File "/mnt/user/motor_deploy/deployer/lib/utils.py", line 98, in pipe_kubectl
    raise RuntimeError(
RuntimeError: kubectl apply configmap failed (rc=1): Error from server (NotFound): error when creating "STDIN": namespaces "mindie-motor" not found
```

**Locating/possible cause**

When `kubectl apply` creates the ConfigMap, the target namespace does not exist.

**Solution**

Create the namespace (run outside the container):

```bash
kubectl create ns mindie-motor
```

Modify job_id in user_config:

```json
"job_id": "mindie-motor",
```

<a id="deployer-missing-mindie-image"></a>

### Missing MindIE image

**Symptom**

The K8s command for querying Pods shows:

```bash
[root@node-1 user]# kubectl get pods -A -owide | grep mindie-motor
mindie-motor                mindie-motor-controller-76c646cb96-xxxxx    0/1     ImagePullBackOff   0              13s     192.168.1.20    node-2                  <none>           <none>
mindie-motor                mindie-motor-coordinator-7868754758-xxxxx   0/1     ImagePullBackOff   0              12s     192.168.1.21    node-2                  <none>           <none>
mindie-motor                vllm-d0-674cb9d6f6-xxxxx                    0/1     ImagePullBackOff   0              12s     192.168.1.22    node-3                  <none>           <none>
mindie-motor                vllm-d1-bf9788ccc-xxxxx                     0/1     ImagePullBackOff   0              12s     192.168.1.23    node-3                  <none>           <none>
mindie-motor                vllm-p0-6df788bd76-xxxxx                    0/1     ImagePullBackOff   0              12s     192.168.1.24    node-3                  <none>           <none>
```

**Locating/possible cause**

The node where the Pod is located cannot pull the image configured in `user_config`.

**Solution**

Install the same corresponding image on all machines in the cluster that may run it.

<a id="deployer-insufficient-resources"></a>

### Insufficient resources

**Symptom**

After the service is started, the server Pod is Pending:

```bash
[root@node-1 user]# kubectl get pods -A -owide | grep mindie-motor
mindie-motor            mindie-motor-controller-74b4654779-xxxxx    0/1     Running            0              10s     192.168.1.30    node-2                  <none>           <none>
mindie-motor            mindie-motor-coordinator-6db9958557-xxxxx   0/1     Running            0              9s      192.168.1.31    node-2                  <none>           <none>
mindie-motor            vllm-d0-7dfdd9dc74-xxxxx                    0/1     Pending            0              9s      <none>           <none>                  <none>           <none>
mindie-motor            vllm-d1-7594754959-xxxxx                    0/1     Pending            0              9s      <none>           <none>                  <none>           <none>
mindie-motor            vllm-p0-69b8846dd4-xxxxx                    0/1     Pending            0              9s      <none>           <none>                  <none>           <none>
```

**Locating/possible cause**

MindIE Motor is not actually executed at this time. The possible causes are as follows:

1. The corresponding NPU is occupied by another task
2. The machine space is insufficient
3. Environment problems

All of these belong to the Deployer phase, and the environment phase is not listed separately.

**Solution**

Run the following on the corresponding machine:

```bash
npu-smi info
```

Check whether the NPU is occupied.

Check the storage space on the corresponding machine, /home, /root, and the public disk /mnt:

```bash
df -h /home
df -h /root
df -h /mnt
```

When the space is full or nearly full, the Pod is Pending at startup.

For environment problems, the causes may be machine network problems, NPU and CPU statuses, K8s component problems, or MindCluster problems.

<a id="deployer-node-selector-mismatch"></a>

### nodeSelector scheduling failure

**Symptom**

After the service is started, the server Pod is Pending, and the K8s query symptom is the same as for insufficient resources:

```bash
[root@node-1 user]# kubectl get pods -A -owide | grep mindie-motor
mindie-motor            mindie-motor-controller-74b4654779-xxxxx    0/1     Running            0              10s     192.168.1.30    node-2                  <none>           <none>
mindie-motor            mindie-motor-coordinator-6db9958557-xxxxx   0/1     Running            0              9s      192.168.1.31    node-2                  <none>           <none>
mindie-motor            vllm-d0-7dfdd9dc74-xxxxx                    0/1     Pending            0              9s      <none>           <none>                  <none>           <none>
mindie-motor            vllm-d1-7594754959-xxxxx                    0/1     Pending            0              9s      <none>           <none>                  <none>           <none>
mindie-motor            vllm-p0-69b8846dd4-xxxxx                    0/1     Pending            0              9s      <none>           <none>                  <none>           <none>
```

**Locating/possible cause**

MindIE Motor is not actually executed at this time. First check the NPU and disk as in insufficient resources, and then run describe on the corresponding Pending Pod to confirm whether the wrong machine was selected:

```bash
kubectl describe pod -n mindie-motor vllm-p0-xxxxx
```

If content similar to the following appears in the events, it is a nodeSelector scheduling failure, not the NPU being occupied or the disk being full:

```output
0/3 nodes are available: 3 node(s) didn't match Pod's node affinity/selector.
```

**Solution**

Check whether `prefill_node_selector` / `decode_node_selector` in user_config (as well as the node_selector of the controller and coordinator) is consistent with the cluster node labels.

```bash
kubectl get nodes --show-labels
```

## Controller/Coordinator/NodeManager Control-Plane Startup and Registration Failures

<a id="control-plane-controller-startup"></a>

### Controller startup failure

**Symptom**

The K8s Pods query shows that only the Controller is abnormal, while the Coordinator and engines are still 1/1:

```bash
[root@node-1 user]# kubectl get pods -A -owide | grep mindie-motor
mindie-motor                mindie-motor-controller-5b565dd99c-xxxxx   0/1     CrashLoopBackOff   3 (25s ago)     2m11s   192.168.1.20   node-2             <none>           <none>
mindie-motor                mindie-motor-coordinator-d8567c954-xxxxx   1/1     Running            0               2m11s   192.168.1.21   node-2             <none>           <none>
mindie-motor                vllm-d0-6bd7477df4-xxxxx                   1/1     Running            0               2m10s   192.168.1.22   node-3             <none>           <none>
mindie-motor                vllm-p0-65cc85fcc5-xxxxx                   1/1     Running            0               2m10s   192.168.1.23   node-3             <none>           <none>
```

The key error of the Controller in showlog is as follows:

```output
ValueError: Configuration validation failed:
  - controller_api_port must be in range 1-65535
```

**Locating/possible cause**

`controller_api_port` is the Controller management-plane listening port, defaulting to `1026`, and generally does not need to be modified. When the configured value is outside 1-65535 (for example, `99999`), the Controller exits in the configuration validation phase.

```json
"motor_controller_config": {
  "api_config": {
    "controller_api_port": 99999
  }
}
```

**Solution**

Change `controller_api_port` back to a valid port (default `1026`) and deploy again.

<a id="control-plane-coordinator-startup"></a>

### Coordinator startup failure

**Symptom**

The K8s Pods query shows that only the Coordinator is abnormal, while the Controller and engines are still 1/1:

```bash
[root@node-1 user]# kubectl get pods -A -owide | grep mindie-motor
mindie-motor                mindie-motor-controller-86bbf8f8-xxxxx      1/1     Running            0               5m15s   192.168.1.20   node-2             <none>           <none>
mindie-motor                mindie-motor-coordinator-847764c579-xxxxx   0/1     CrashLoopBackOff   5 (35s ago)     5m14s   192.168.1.21   node-2             <none>           <none>
mindie-motor                vllm-d0-67b88d9d74-xxxxx                    1/1     Running            0               5m14s   192.168.1.22   node-3             <none>           <none>
mindie-motor                vllm-p0-bb66b56f-xxxxx                      1/1     Running            0               5m14s   192.168.1.23   node-3             <none>           <none>
```

The Coordinator in showlog prints:

```output
Current node role: ROLE=coordinator
(MainProcess pid=128) INFO 08-28 19:56:06 [config][coordinator.py:480] Using encryption algorithm: PBKDF2_SHA256
(MainProcess pid=128) ERROR 08-28 19:56:06 [config][coordinator.py:1026] Configuration validation failed:
(MainProcess pid=128) ERROR 08-28 19:56:06 [config][coordinator.py:1026]   - coordinator_api_infer_port must be in range 1-65535
(MainProcess pid=128) ERROR 08-28 19:56:06 [config][coordinator.py:811] Failed to create configuration instance: Configuration validation failed:
(MainProcess pid=128) ERROR 08-28 19:56:06 [config][coordinator.py:811]   - coordinator_api_infer_port must be in range 1-65535
Traceback (most recent call last):
  File "<frozen runpy>", line 198, in _run_module_as_main
  File "<frozen runpy>", line 88, in _run_code
  File "/usr/local/python3.11.10/lib/python3.11/site-packages/motor/coordinator/main.py", line 16, in <module>
    from motor.coordinator.daemon.coordinator_daemon import CoordinatorDaemon
  ...
  File "/usr/local/python3.11.10/lib/python3.11/site-packages/motor/coordinator/api_client/conductor_api_client.py", line 62, in ConductorApiClient
    coordinator_config = CoordinatorConfig.from_json()
                         ^^^^^^^^^^^^^^^^^^^^^^^^^^^^^
  File "/usr/local/python3.11.10/lib/python3.11/site-packages/motor/config/coordinator.py", line 801, in from_json
    config.validate_config()
  File "/usr/local/python3.11.10/lib/python3.11/site-packages/motor/config/coordinator.py", line 1027, in validate_config
    raise ValueError(error_msg)
ValueError: Configuration validation failed:
  - coordinator_api_infer_port must be in range 1-65535
```

**Locating/possible cause**

`coordinator_api_infer_port` is the Coordinator inference-plane listening port, defaulting to `1025`, and generally does not need to be modified. When a value outside the TCP port range is written (for example, `99999`), the Coordinator exits in the configuration validation phase.

```json
"motor_coordinator_config": {
  "api_config": {
    "coordinator_api_infer_port": 99999
  }
}
```

**Solution**

Change `coordinator_api_infer_port` back to a valid port (default `1025`) and deploy again.

<a id="control-plane-endpoint-readiness"></a>

### readiness failure in the large EP / multi-endpoint scenario

**Symptom**

The K8s Pods query shows all 1/1, and the status code is not representative:

```bash
[root@node-1 user]# kubectl get pods -A -owide | grep mindie-motor
mindie-motor             mindie-motor-controller-85757d5469-xxxxx    1/1     Running            0              4m44s   192.168.1.20   node-2             <none>           <none>
mindie-motor             mindie-motor-coordinator-7b459ddb89-xxxxx   1/1     Running            0              4m43s   192.168.1.21   node-2             <none>           <none>
mindie-motor             vllm-d0-7466b6999f-xxxxx                    1/1     Running            0              4m43s   192.168.1.22   node-3             <none>           <none>
mindie-motor             vllm-p0-7b856f59f8-xxxxx                    1/1     Running            0              4m43s   192.168.1.23   node-3             <none>           <none>
```

In showlog, the engine node prints ERROR and still continues to start, with `Device Count` / `Endpoint Count` being 0, no NativeEngine service port in the Port Matrix, and `Register success` may still appear afterwards:

```output
Current node role: ROLE=decode
(MainProcess pid=237) INFO 08-28 21:59:56 [config][node_manager.py:788] Using 1 devices from config for role decode
(MainProcess pid=237) ERROR 08-28 21:59:56 [config][node_manager.py:692] Failed to get device count from config: Device count (1) must bigger than or equal to devices per dp (2) and dp must be bigger than 0
(MainProcess pid=237) INFO 08-28 21:59:56 [config][node_manager.py:435] Configuration loading completed
...
(NodeManager pid=237) INFO 08-28 21:59:56 [utils][port_allocator.py:48] [Port Matrix] NodeManager   0.0.0.0         1026    TCP     auto        NM API
...
(NodeManager pid=237) INFO 08-28 21:59:56 [utils][config_runtime.py:28]     ├─ Device Count:        0
(NodeManager pid=237) INFO 08-28 21:59:56 [utils][config_runtime.py:28]     ├─ Multi Endpoints:     True
(NodeManager pid=237) INFO 08-28 21:59:56 [utils][config_runtime.py:28]     ├─ Endpoint Count:      0
...
(NodeManager pid=237) INFO 08-28 21:59:56 [utils][config_runtime.py:28]     ├─ TP Size:          TP=2
(NodeManager pid=237) INFO 08-28 21:59:56 [utils][config_runtime.py:28]     └─ World Size:       World Size=2
...
(NodeManager pid=237) INFO 08-28 21:59:56 [node_manager][controller_api_client.py:97] Register success!
```

vLLM is not started. The inference request cannot succeed with curl:

```bash
[root@node-1]# curl http://192.168.1.1:30101/v1/completions -H "Content-Type: application/json" -d '{"model":"qwen","prompt":"who are you?","max_tokens":32}'

{"error":{"message":"Service is not available","type":"Service Unavailable","param":null,"code":503}}
```

**Locating/possible cause**

Multi-endpoint requires the number of cards to be no less than the number of devices of each DP (`device_num >= devices_per_dp`, where `devices_per_dp = TP × PP × PCP`). When `tensor_parallel_size` is written to be greater than `p_pod_npu_num` / `d_pod_npu_num` on 1P1D (for example, 1 card, TP=2), the NodeManager does not exit, but only sets device / endpoint to 0, and vLLM cannot be started. A full multi-card large EP additionally requires the corresponding scale; this entry is the same validation observed on a small scale.

```json
"motor_deploy_config": {
  "p_pod_npu_num": 1,
  "d_pod_npu_num": 1
},
"motor_engine_prefill_config": {
  "engine_config": {
    "tensor_parallel_size": 2
  }
},
"motor_engine_decode_config": {
  "engine_config": {
    "tensor_parallel_size": 2
  }
}
```

**Solution**

Change `tensor_parallel_size` back to be consistent with the number of cards (`1` in this environment) and deploy again.

<a id="control-plane-prefill-readiness"></a>

### Readiness / liveness probes stay false, with continuous 503 responses

**Symptom**

In PD disaggregation, the Coordinator needs both a usable Prefill and a usable Decode. When only Prefill is misconfigured (Decode remains normal), the engine Pods do not all go CrashLoop: D remains 1/1, and P repeatedly exits. The Coordinator process also remains 1/1 (`/readiness` may still return HTTP 200 when there is no instance), but inference returns 503.

The K8s Pods query shows that only P is abnormal, while D and the control plane remain 1/1. At the moment of restart, Terminating may be superimposed on Pending:

```bash
[root@node-1 user]# kubectl get pods -A -owide | grep mindie-motor
mindie-motor             mindie-motor-controller-66666898bb-xxxxx    1/1     Running            0              86s     192.168.1.20   node-2             <none>           <none>
mindie-motor             mindie-motor-coordinator-7754c9c4f6-xxxxx   1/1     Running            0              86s     192.168.1.21   node-2             <none>           <none>
mindie-motor             vllm-d0-65bf54dcd7-xxxxx                    1/1     Running            0              85s     192.168.1.22   node-3             <none>           <none>
mindie-motor             vllm-p0-7cd465bd7d-xxxxx                    0/1     Pending            0              5s      <none>           <none>                  <none>           <none>
mindie-motor             vllm-p0-7cd465bd7d-xxxxx                    1/1     Terminating        1 (76s ago)    57s     192.168.1.23   node-3             <none>           <none>
```

The engine Pod has no readiness probe by default. After P is restarted, the status code becomes 1/1 again, so do not look only at Running. Compare AGE: P being clearly shorter than D and the control plane indicates a recent restart.

```bash
[root@node-1 user]# kubectl get pods -A -owide | grep mindie-motor
mindie-motor             mindie-motor-controller-66666898bb-xxxxx    1/1     Running            0              2m56s   192.168.1.20   node-2             <none>           <none>
mindie-motor             mindie-motor-coordinator-7754c9c4f6-xxxxx   1/1     Running            0              2m56s   192.168.1.21   node-2             <none>           <none>
mindie-motor             vllm-d0-65bf54dcd7-xxxxx                    1/1     Running            0              2m55s   192.168.1.22   node-3             <none>           <none>
mindie-motor             vllm-p0-7cd465bd7d-xxxxx                    1/1     Running            0              41s     192.168.1.23   node-3             <none>           <none>
```

The showlog of the P node is the same as that of "NodeManager startup failure", with the role being prefill:

```output
Current node role: ROLE=prefill
(MainProcess pid=250) ERROR 08-28 21:42:40 [config][config_utils.py:434] Configuration validation failed:
(MainProcess pid=250) ERROR 08-28 21:42:40 [config][config_utils.py:434]   - log_level must be one of: DEBUG, INFO, WARNING, ERROR
ValueError: Configuration validation failed:
  - log_level must be one of: DEBUG, INFO, WARNING, ERROR
```

The coordinator showlog may not contain any ERROR. The inference request returns 503:

```bash
[root@node-1]# curl http://192.168.1.1:30101/v1/completions -H "Content-Type: application/json" -d '{"model":"qwen","prompt":"who are you?","max_tokens":32}'

{"error":{"message":"Service is not available","type":"Service Unavailable","param":null,"code":503}}
```

**Locating/possible cause**

This is the same 503 as in "Registration with the Controller failed": the Coordinator has not gathered serviceable instances; the difference is that here D is up and only P is down. Setting only the `log_level` of Prefill to an invalid value reproduces it:

```json
"motor_engine_prefill_config": {
  "motor_nodemanger_config": {
    "logging_config": {
      "log_level": "FOO"
    }
  }
}
```

**Solution**

Change the `log_level` of Prefill back to `INFO` (or delete the `motor_nodemanger_config`) and deploy again.

<a id="control-plane-node-manager-startup"></a>

### NodeManager startup failure

**Symptom**

The K8s Pods query shows that the controller and coordinator remain 1/1 while the engine Pod repeatedly exits. At the moment of restart, Terminating may be superimposed on Pending; the engine has no readiness probe, and 1/1 may be shown again after a while. At that time, check AGE / RESTARTS instead of only the status code.

```bash
[root@node-1 user]# kubectl get pods -A -owide | grep mindie-motor
mindie-motor             mindie-motor-controller-79f9fb77d6-xxxxx   1/1     Running            0              2m20s   192.168.1.20   node-2             <none>           <none>
mindie-motor             mindie-motor-coordinator-ccb94b47c-xxxxx  1/1     Running            0              2m19s   192.168.1.21   node-2             <none>           <none>
mindie-motor             vllm-d0-7947df56cf-xxxxx                   1/1     Terminating        1 (77s ago)    57s     192.168.1.22   node-3             <none>           <none>
mindie-motor             vllm-d0-7947df56cf-xxxxx                   0/1     Pending            0              5s      <none>           <none>                  <none>           <none>
mindie-motor             vllm-p0-74b8bddd94-xxxxx                   1/1     Terminating        1 (77s ago)    58s     192.168.1.23   node-3             <none>           <none>
mindie-motor             vllm-p0-74b8bddd94-xxxxx                   0/1     Pending            0              5s      <none>           <none>                  <none>           <none>
```

The engine node (NodeManager) in showlog prints:

```output
Current node role: ROLE=decode
(MainProcess pid=250) INFO 08-28 21:26:44 [config][node_manager.py:663] Role from environment: decode
(MainProcess pid=250) INFO 08-28 21:26:44 [config][node_manager.py:664] Role from config: PDRole.ROLE_D
(MainProcess pid=250) ERROR 08-28 21:26:44 [config][config_utils.py:434] Configuration validation failed:
(MainProcess pid=250) ERROR 08-28 21:26:44 [config][config_utils.py:434]   - log_level must be one of: DEBUG, INFO, WARNING, ERROR
Traceback (most recent call last):
  File "<frozen runpy>", line 198, in _run_module_as_main
  File "<frozen runpy>", line 88, in _run_code
  File "/usr/local/python3.11.10/lib/python3.11/site-packages/motor/node_manager/main.py", line 22, in <module>
    from motor.node_manager.node_manager import NodeManager
  ...
  File "/usr/local/python3.11.10/lib/python3.11/site-packages/motor/node_manager/api_client/controller_api_client.py", line 75, in ControllerApiClient
    nodemanager_config = NodeManagerConfig.from_json()
                         ^^^^^^^^^^^^^^^^^^^^^^^^^^^^^
  File "/usr/local/python3.11.10/lib/python3.11/site-packages/motor/config/node_manager.py", line 430, in from_json
    config.validate_config()
  File "/usr/local/python3.11.10/lib/python3.11/site-packages/motor/config/node_manager.py", line 863, in validate_config
    raise_if_config_errors(errors)
  File "/usr/local/python3.11.10/lib/python3.11/site-packages/motor/config/config_utils.py", line 435, in raise_if_config_errors
    raise ValueError(error_msg)
ValueError: Configuration validation failed:
  - log_level must be one of: DEBUG, INFO, WARNING, ERROR
```

**Locating/possible cause**

The valid values of `log_level` are `DEBUG`, `INFO`, `WARNING`, and `ERROR`, defaulting to `INFO`, and generally do not need to be modified. When an invalid value is written (for example, `FOO`), the NodeManager exits in the configuration validation phase. This field is in `motor_nodemanger_config` under the P/D engine configuration (note the key spelling).

```json
"motor_engine_prefill_config": {
  "motor_nodemanger_config": {
    "logging_config": {
      "log_level": "FOO"
    }
  }
},
"motor_engine_decode_config": {
  "motor_nodemanger_config": {
    "logging_config": {
      "log_level": "FOO"
    }
  }
}
```

**Solution**

Change `log_level` back to a valid value (default `INFO`), or delete the configuration in `motor_nodemanger_config` and deploy again.

<a id="control-plane-controller-registration"></a>

### Registration with the Controller failed

**Symptom**

The K8s Pods query shows all 1/1. The engine Pod has no readiness probe by default; `1/1` only indicates that the container is running, not that the instance is registered, and not that inference is possible.

```bash
[root@node-1 user]# kubectl get pods -A -owide | grep mindie-motor
mindie-motor             mindie-motor-controller-7787454458-xxxxx    1/1     Running            0              6m51s   192.168.1.20   node-2             <none>           <none>
mindie-motor             mindie-motor-coordinator-7f9b687f98-xxxxx   1/1     Running            0              6m51s   192.168.1.21   node-2             <none>           <none>
mindie-motor             vllm-d0-f5bc4694-xxxxx                      1/1     Running            0              6m50s   192.168.1.22   node-3             <none>           <none>
mindie-motor             vllm-p0-777dd6c7d-xxxxx                     1/1     Running            0              6m50s   192.168.1.23   node-3             <none>           <none>
```

The deployment interface keeps waiting for the engine to be ready, and the progress does not increase:

```output
━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━
  Waiting for pod running: [2/2]
━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━
[vllm-d0-f5bc4694-xxxxx], line:[409], err:[94][_____]:  10%|█████▊                                                    | 10/100
[vllm-p0-777dd6c7d-xxxxx], line:[409], err:[94][_____]:  10%|█████▋                                                   | 10/100
```

The coordinator showlog may not contain any ERROR. The inference request returns 503:

```bash
[root@node-1]# curl http://192.168.1.1:30101/v1/completions -H "Content-Type: application/json" -d '{"model":"qwen","prompt":"who are you?","max_tokens":32}'

{"error":{"message":"Service is not available","type":"Service Unavailable","param":null,"code":503}}
```

**Locating/possible cause**

`controller_api_dns` is the address used by the NodeManager / Coordinator to access the Controller. In K8s deployment, the Deployer injects the actual Service name, and it generally does not need to be modified in user_config. After a nonexistent name is written, the process can often still start, but the scheduling side cannot get usable P/D instances. `Service is not available` indicates that the Coordinator currently has no usable P/D instances; do not search only for ERROR in the coordinator logs.

```json
"motor_controller_config": {
  "api_config": {
    "controller_api_port": 1026,
    "controller_api_dns": "not-exist.invalid"
  }
}
```

**Solution**

Delete the incorrect `controller_api_dns` (or change it back to the actual Controller Service name in the cluster) and deploy again.

## Inference Engine Deployment Failures

<a id="inference-engine-a5-ub-library"></a>

### UB library loading failure in the A5 container

**Symptom**

When the A5 inference container starts, the UB library fails to be loaded, and the log reports `GLIBC_x.y not found`.

**Locating/possible cause**

Run `ldd --version` on the host that runs the A5 inference container, check the glibc version in the first line of the output, and compare it with the base system version of the MindIE Motor A5 official image in use:

| Image Type | glibc Version |
| --- | --- |
| `a5-ubuntu22.04` | 2.35 |
| `a5-openeuler24.03` | 2.38 |

If the host glibc version is higher than the version in the container, combined with the library path in the log and `GLIBC_x.y not found`, confirm whether the UB user-mode library mounted from the host into the container depends on a glibc version that the container does not provide.

**Solution**
**Solution 1: (recommended) adjust the host environment.** Select a supported host system and the matching UB driver so that the host glibc version is not higher than the version in the container, and confirm that the mounted UB library can be loaded by the glibc in the container.

**Solution 2: install the UB dependency in the container.**

Prepare the inference image first. The UB user-mode components in the image should be compatible with the UB kernel driver of the host. If the image has not yet integrated the UB dependency, see [Guide to Integrating UMDK into the Container Base Image](https://www.hiascend.com/document/detail/zh/mindcluster/latest/clustersched/dlug/docs/zh/scheduling/07_references/02_common_operations.md#%E5%AE%B9%E5%99%A8%E5%9F%BA%E7%A1%80%E9%95%9C%E5%83%8F%E9%9B%86%E6%88%90umdk%E5%AE%89%E8%A3%85%E6%8C%87%E5%AF%BC) to integrate the matching components into the image.

- **Kubernetes deployment**
  1. In the YAML template, append the following environment variable to the `spec.template.spec.containers[name=mindie-server].env` list of each inference role:

     ```yaml
     - name: ASCEND_UB_DRV_MOUNT
       value: "False"
     ```

  2. Switch the inference image in the deployment configuration to the image with the UB dependency integrated, and then run the original Kubernetes deployment command so that the modified template and image take effect together.

- **Docker-only deployment**
  1. Before running `docker_deploy.py --start` on the host, edit `examples/deployer/lib/constant.py`, and add `-e ASCEND_UB_DRV_MOUNT=False` to the [`ENTER_DOCKER_RUN_A5`](https://gitcode.com/Ascend/MindIE-Motor/blob/caa8cc613d61e5851a53c4cf0e814aa9f73fb7ed/examples/deployer/lib/constant.py#L576) template used by the inference container. If A5 Pod16 is used, modify [`ENTER_DOCKER_RUN_A5_POD16`](https://gitcode.com/Ascend/MindIE-Motor/blob/caa8cc613d61e5851a53c4cf0e814aa9f73fb7ed/examples/deployer/lib/constant.py#L616). Taking the A5 template as an example, add a new line below the first line of `docker run`:

     ```python
     ENTER_DOCKER_RUN_A5 = """docker run -it --name "$NAME" -u root \\
         -e ASCEND_UB_DRV_MOUNT=False \\
     ```

  2. Change `motor_deploy_config.image_name` to the image with the UB dependency integrated, and then run the original `docker_deploy.py --start` command on the host, so that the deployment script starts the inference container according to the modified template.

<a id="inference-engine-invalid-model-path"></a>

### user_config category: incorrect weight path

**Symptom**

When the model weight path in user_config is written incorrectly, the Deployer can still start the Pod, and the failure appears in the engine node showlog.

For example, the correct path is `/correct_weight_path/ExampleModel-70B-Instruct`, and it is mistakenly written as `/wrong_weight_path/ExampleModel-70B-Instruct`.

The P node in showlog prints:

```output
INFO 08-27 16:17:42 parsed arg_list: [..., '--model', '/wrong_weight_path/ExampleModel-70B-Instruct', ...]
ERROR:    Traceback (most recent call last):
  File "/usr/local/python3.11.10/lib/python3.11/site-packages/transformers/utils/hub.py", line 422, in cached_files
    hf_hub_download(
  ...
huggingface_hub.errors.HFValidationError: Repo id must be in the form 'repo_name' or 'namespace/repo_name': '/wrong_weight_path/ExampleModel-70B-Instruct'. Use `repo_type` argument if needed.

The above exception was the direct cause of the following exception:

Traceback (most recent call last):
  ...
  File "/usr/local/python3.11.10/lib/python3.11/site-packages/transformers/utils/hub.py", line 473, in cached_files
    raise OSError(f"{e}") from e
OSError: Repo id must be in the form 'repo_name' or 'namespace/repo_name': '/wrong_weight_path/ExampleModel-70B-Instruct'. Use `repo_type` argument if needed.

ERROR:    Application startup failed. Exiting.
(NodeManager pid=237) ERROR 08-27 16:19:26 [node_manager][heartbeat_manager.py:267] Failed to get engine server status from 192.168.1.12:10001: send request http://192.168.1.12:10001/status error: HTTPConnectionPool(host='192.168.1.12', port=10001): Max retries exceeded with url: /status (Caused by NewConnectionError("HTTPConnection(host='192.168.1.12', port=10001): Failed to establish a new connection: [Errno 111] Connection refused"))
```

**Locating/possible cause**

The weight directory specified by `model` does not exist in the engine container. vLLM attempts to parse the path as a Hugging Face repository ID, exits after the parsing fails, so the NodeManager cannot connect to the engine. After detecting the engine process exit, the NodeManager directly reports a fault to the Controller, without waiting for consecutive heartbeat anomalies to reach the threshold. The NodeManager does not exit itself for this reason.

**Solution**

Check the weight mounting paths in the Prefill and Decode containers, and ensure that `model` in `user_config.json` points to a weight directory accessible in the container. Restarting only the engine cannot fix a path error.
