# Deployment Failure Diagnosis Guide

## Overview of Deployment Failure Cases

Identify the root cause quickly based on the deployment failure symptom, and then fix the issue according to the corresponding solution.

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
      <td rowspan="4">Deployer stage</td>
      <td>1</td>
      <td>The Deployer is interrupted while creating the ConfigMap, reporting <code>namespaces "mindie-motor" not found</code></td>
      <td>Kubernetes resource delivery</td>
      <td><strong><a href="#deployer-namespace-not-created">Namespace not created</a></strong></td>
      <td>Create the namespace and confirm that job_id matches it</td>
    </tr>
    <tr>
      <td>2</td>
      <td>The Controller, Coordinator, or engine Pod is <code>0/1 ImagePullBackOff</code> and cannot start the container</td>
      <td>Kubernetes image pull</td>
      <td><strong><a href="#deployer-missing-mindie-image">MindIE image missing</a></strong></td>
      <td>Prepare the same image on all nodes where the Pods may be scheduled</td>
    </tr>
    <tr>
      <td>3</td>
      <td>The engine Pod stays <code>0/1 Pending</code> for a long time, with no node or IP assigned yet and the Motor process not running; further resource and event inspection is required</td>
      <td>Kubernetes engine Pod scheduling</td>
      <td><strong><a href="#deployer-insufficient-resources">Insufficient resources</a></strong></td>
      <td>Check NPU occupancy, disk space, and the status of the network, K8s, and MindCluster</td>
    </tr>
    <tr>
      <td>4</td>
      <td>The engine Pod is <code>0/1 Pending</code>; the <code>describe pod</code> event explicitly reports <code>didn't match Pod's node affinity/selector</code></td>
      <td>Kubernetes specified-node deployment</td>
      <td><strong><a href="#deployer-node-selector-mismatch">nodeSelector scheduling failure</a></strong></td>
      <td>Align the node selector with the node labels</td>
    </tr>
    <tr>
      <td rowspan="6">Control plane startup and registration stage</td>
      <td>1</td>
      <td>The Controller Pod is <code>0/1 CrashLoopBackOff</code>, and its log reports <code>OverflowError: bind(): port must be 0-65535</code>; other Pods run normally</td>
      <td>Kubernetes control plane startup</td>
      <td><strong><a href="#control-plane-controller-startup">Controller startup failure</a></strong></td>
      <td>Change it to a valid port (default 1026) and redeploy</td>
    </tr>
    <tr>
      <td>2</td>
      <td>The Coordinator Pod is <code>0/1 CrashLoopBackOff</code>, and its log reports <code>coordinator_api_infer_port must be in range 1-65535</code></td>
      <td>Kubernetes control plane startup</td>
      <td><strong><a href="#control-plane-coordinator-startup">Coordinator startup failure</a></strong></td>
      <td>Change it to a valid port (default 1025) and redeploy</td>
    </tr>
    <tr>
      <td>3</td>
      <td>Pods show <code>1/1 Running</code>, but the NodeManager log shows <code>Device Count: 0</code> and <code>Endpoint Count: 0</code>, vLLM is not started, and inference returns <code>Service is not available</code></td>
      <td>Large EP / multiple Endpoints; the document uses a 1P1D configuration with single-card TP=2 as an example</td>
      <td><strong><a href="#control-plane-endpoint-readiness">Readiness failure in large EP / multiple Endpoint scenarios</a></strong></td>
      <td>Align the parallel configuration with the available card count; in the example, change TP to 1</td>
    </tr>
    <tr>
      <td>4</td>
      <td>The Prefill (P) instance repeatedly exits or is recreated while Decode (D) stays normal; the P log reports an invalid log_level, and inference keeps returning HTTP 503 / <code>Service is not available</code></td>
      <td>Kubernetes PD disaggregation (only the P side is abnormal)</td>
      <td><strong><a href="#control-plane-prefill-readiness">Readiness/liveness probes false for a long time and repeated 503s</a></strong></td>
      <td>Change the Prefill log_level to INFO, or remove the configuration and redeploy</td>
    </tr>
    <tr>
      <td>5</td>
      <td>The engine Pod repeatedly exits or restarts while the Controller and Coordinator run normally; the NodeManager log reports <code>log_level must be one of: DEBUG, INFO, WARNING, ERROR</code></td>
      <td>Kubernetes engine Pod startup</td>
      <td><strong><a href="#control-plane-node-manager-startup">NodeManager startup failure</a></strong></td>
      <td>Change it to a valid log level (default INFO), or remove the configuration and redeploy</td>
    </tr>
    <tr>
      <td>6</td>
      <td>All Pods show <code>1/1 Running</code>, but deployment keeps waiting for the engine to be ready (stuck at 10% in the example), and inference returns HTTP 503 / <code>Service is not available</code></td>
      <td>Kubernetes PD disaggregation (registering with the Controller)</td>
      <td><strong><a href="#control-plane-controller-registration">Registration with the Controller fails</a></strong></td>
      <td>Remove the incorrect configuration, or change it to the actual Controller Service name and redeploy</td>
    </tr>
    <tr>
      <td rowspan="2">Inference engine stage</td>
      <td>1</td>
      <td>The A5 inference container fails to load the UB library at startup, possibly reporting <code>GLIBC_x.y not found</code></td>
      <td>A5 container deployment</td>
      <td><strong><a href="#inference-engine-a5-ub-library">UB library load failure in the A5 container</a></strong></td>
      <td>Adjust the host environment, or disable automatic mounting of UB dependencies and install the matching dependencies inside the container</td>
    </tr>
    <tr>
      <td>2</td>
      <td>The vLLM log reports a weight-path related <code>HFValidationError</code> / <code>OSError</code> and fails to start; subsequently the NodeManager is refused when connecting to the engine port and exits</td>
      <td>Kubernetes inference engine weight loading</td>
      <td><strong><a href="#inference-engine-invalid-model-path">user_config category: incorrect weight path</a></strong></td>
      <td>Change the prefill/decode model to the actual weight directory</td>
    </tr>
  </tbody>
</table>

## Deployment Components and Link

Motor has 4 components:

- **Deployer**: a Kubernetes-based deployment script tool that reads `user_config`, generates YAML, and delivers it via `kubectl apply`. Environment-related issues such as namespace / image / Pending / network / NPU / disk / MindCluster all belong to this stage.
- **Controller**: the cluster control plane. After the NodeManager registers, it assembles the P/D instances and distributes identities (StartCmd), then collects heartbeats and performs fault isolation.
- **Coordinator**: the inference request entry and scheduler. A successful deployment is determined by the inference request curl succeeding, not by the Pod status code.
- **NodeManager**: the node agent inside each engine Pod. It registers with the Controller, receives the identity, directly starts the local vLLM process, and reports health.

The inference engine is **vLLM**, and **vLLM-Ascend** is the plugin that enables vLLM to run on Ascend NPUs. Engine Server has been sunset; the engine is now started natively: NodeManager directly runs `vllm serve` without inserting an Engine Server process in between.

Deployment link: Deployer → K8s Pod → Controller / Coordinator / NodeManager → vLLM (including loading weights into device memory).

Compare symptoms by stage: K8s Pod, K8s node, deployment UI, showlog, and device memory.

## Successful Deployment Example

**A successful deployment (i.e., the service is ready) is determined by the inference request curl succeeding.** The Pod status code `1/1` is not representative: the engine has no readiness probe, and the Coordinator `/readiness` may still return HTTP 200 when there are no instances.

The following is the information visible after a successful deployment. All Pod status codes being 1/1 is only a common accompanying symptom, not a criterion.

```bash
[root@node-1 user]# kubectl get pods -A -owide | grep mindie-motor
mindie-motor              mindie-motor-controller-7f4665d8dd-xxxxx    1/1     Running            0              9m41s   192.168.1.10    node-1                  <none>           <none>
mindie-motor              mindie-motor-coordinator-5d49bd65fd-xxxxx   1/1     Running            0              9m40s   192.168.1.11    node-2                  <none>           <none>
mindie-motor              vllm-d0-7cddfd5f6d-xxxxx                    1/1     Running            0              9m40s   192.168.1.12    node-3                  <none>           <none>
mindie-motor              vllm-p0-8bb7795-xxxxx                       1/1     Running            0              9m40s   192.168.1.14    node-3                  <none>           <none>
```

The deployment UI prints the following information:

```output
2026-08-26 16:39:38,832 - INFO - all deploy end.
2026-08-26 16:39:38,832 - INFO - Deploy complete.
━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━
  Waiting for pod running: [3/3]
━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━
[vllm-d0-7cddfd5f6d-xxxxx], line:[349], err:[0][_____]: 100%|███████████████████████████████████████████████████████| 100/100 [03:39<00:00]
[vllm-p0-8bb7795-xxxxx], line:[310], err:[0][_____]: 100%|██████████████████████████████████████████████████████████| 100/100 [03:39<00:00]
```

The corresponding NPU device memory is fully loaded:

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

The inference request curl succeeds (success criterion):

```bash
[root@node-1]# curl http://192.168.1.1:31015/v1/completions -H "Content-Type: application/json" -d '{"model":"qwen","prompt":"who are you?","max_tokens":32}'
```

```output
{"id":"cmpl-xxxxxxxxxxxxxxxx","object":"text_completion","created":1787744836,"model":"qwen","choices":[{"index":0,"text":" I am a large language model created by Alibaba Cloud. I am called Qwen. How can I assist you today?","logprobs":null,"finish_reason":"stop","stop_reason":151643,"prompt_logprobs":null,"routed_experts":null}],"service_tier":null,"system_fingerprint":"vllm-0.23.0-xxxxxxxx","usage":{"prompt_tokens":4,"total_tokens":29,"completion_tokens":25,"prompt_tokens_details":{"cached_tokens":0}},"kv_transfer_params":null}
```

## Deployer Stage Deployment Failures

<a id="deployer-namespace-not-created"></a>

### Namespace Not Created

**Symptom**

The deployment UI prints:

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

**Diagnosis / Possible Cause**

The target namespace does not exist when `kubectl apply` creates the ConfigMap.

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

### MindIE Image Missing

**Symptom**

The K8s command querying Pods shows:

```bash
[root@node-1 user]# kubectl get pods -A -owide | grep mindie-motor
mindie-motor                mindie-motor-controller-76c646cb96-xxxxx    0/1     ImagePullBackOff   0              13s     192.168.1.20    node-2                  <none>           <none>
mindie-motor                mindie-motor-coordinator-7868754758-xxxxx   0/1     ImagePullBackOff   0              12s     192.168.1.21    node-2                  <none>           <none>
mindie-motor                vllm-d0-674cb9d6f6-xxxxx                    0/1     ImagePullBackOff   0              12s     192.168.1.22    node-3                  <none>           <none>
mindie-motor                vllm-d1-bf9788ccc-xxxxx                     0/1     ImagePullBackOff   0              12s     192.168.1.23    node-3                  <none>           <none>
mindie-motor                vllm-p0-6df788bd76-xxxxx                    0/1     ImagePullBackOff   0              12s     192.168.1.24    node-3                  <none>           <none>
```

**Diagnosis / Possible Cause**

The node where the Pod is located cannot pull the image configured in `user_config`.

**Solution**

The same image must be installed on all machines in the cluster where the workload runs.

<a id="deployer-insufficient-resources"></a>

### Insufficient Resources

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

**Diagnosis / Possible Cause**

At this point MindIE Motor is not actually running. The possible causes are as follows:

1. The corresponding NPU is occupied by other tasks
2. Insufficient machine disk space
3. Environment issues

All of the above belong to the Deployer stage; the environment stage is not listed separately.

**Solution**

Run the following on the corresponding machine:

```bash
npu-smi info
```

Confirm whether the NPU is occupied.

Query the storage space on the corresponding machine, including /home, /root, and the shared disk /mnt:

```bash
df -h /home
df -h /root
df -h /mnt
```

If the disk is full or nearly full, the Pod will be Pending when started.

Environment issues may be machine network problems, NPU and CPU status, K8s component problems, MindCluster problems, and so on.

<a id="deployer-node-selector-mismatch"></a>

### nodeSelector Scheduling Failure

**Symptom**

After the service is started, the Server Pod is Pending; the K8s query result is the same as for insufficient resources:

```bash
[root@node-1 user]# kubectl get pods -A -owide | grep mindie-motor
mindie-motor            mindie-motor-controller-74b4654779-xxxxx    0/1     Running            0              10s     192.168.1.30    node-2                  <none>           <none>
mindie-motor            mindie-motor-coordinator-6db9958557-xxxxx   0/1     Running            0              9s      192.168.1.31    node-2                  <none>           <none>
mindie-motor            vllm-d0-7dfdd9dc74-xxxxx                    0/1     Pending            0              9s      <none>           <none>                  <none>           <none>
mindie-motor            vllm-d1-7594754959-xxxxx                    0/1     Pending            0              9s      <none>           <none>                  <none>           <none>
mindie-motor            vllm-p0-69b8846dd4-xxxxx                    0/1     Pending            0              9s      <none>           <none>                  <none>           <none>
```

**Diagnosis / Possible Cause**

At this point MindIE Motor is not actually running. After first checking the NPU and disk as for insufficient resources, run describe on the Pending Pod to confirm whether the wrong machine was selected:

```bash
kubectl describe pod -n mindie-motor vllm-p0-xxxxx
```

If the event contains content similar to the following, it is a nodeSelector scheduling failure, not NPU occupancy or a full disk:

```output
0/3 nodes are available: 3 node(s) didn't match Pod's node affinity/selector.
```

**Solution**

Check whether the `prefill_node_selector` / `decode_node_selector` in user_config (as well as the Controller and Coordinator node_selector) match the cluster node labels.

```bash
kubectl get nodes --show-labels
```

## Controller/Coordinator/NodeManager Control Plane Startup and Registration Failures

<a id="control-plane-controller-startup"></a>

### Controller Startup Failure

**Symptom**

The K8s query of Pods shows that only the Controller is abnormal, while the Coordinator and engine remain 1/1:

```bash
[root@node-1 user]# kubectl get pods -A -owide | grep mindie-motor
mindie-motor                mindie-motor-controller-5b565dd99c-xxxxx   0/1     CrashLoopBackOff   3 (25s ago)     2m11s   192.168.1.20   node-2             <none>           <none>
mindie-motor                mindie-motor-coordinator-d8567c954-xxxxx   1/1     Running            0               2m11s   192.168.1.21   node-2             <none>           <none>
mindie-motor                vllm-d0-6bd7477df4-xxxxx                   1/1     Running            0               2m10s   192.168.1.22   node-3             <none>           <none>
mindie-motor                vllm-p0-65cc85fcc5-xxxxx                   1/1     Running            0               2m10s   192.168.1.23   node-3             <none>           <none>
```

The Controller log in showlog prints:

```output
Current node role: ROLE=controller
(MainProcess pid=30) INFO 08-28 17:58:05 [config][config_utils.py:414] Loading configuration file: /usr/local/Ascend/pyMotor/conf/user_config.json
(MainProcess pid=30) INFO 08-28 17:58:05 [config][config_utils.py:416] Successfully loaded configuration file: /usr/local/Ascend/pyMotor/conf/user_config.json
Traceback (most recent call last):
  File "<frozen runpy>", line 198, in _run_module_as_main
  File "<frozen runpy>", line 88, in _run_code
  File "/usr/local/python3.11.10/lib/python3.11/site-packages/motor/controller/main.py", line 47, in <module>
    exit_code = main()
  File "/usr/local/python3.11.10/lib/python3.11/site-packages/motor/controller/main.py", line 40, in main
    run_port_setup_or_exit(apply_controller_ports, config)
  File "/usr/local/python3.11.10/lib/python3.11/site-packages/motor/common/utils/port_allocator.py", line 324, in run_port_setup_or_exit
    apply_fn(config)
  File "/usr/local/python3.11.10/lib/python3.11/site-packages/motor/common/utils/port_allocator.py", line 254, in apply_controller_ports
    api.controller_api_port = PortAllocator.allocate_strict(
  File "/usr/local/python3.11.10/lib/python3.11/site-packages/motor/common/utils/port_allocator.py", line 90, in allocate_strict
    if PortAllocator.probe_tcp(host, port, timeout=timeout):
  File "/usr/local/python3.11.10/lib/python3.11/site-packages/motor/common/utils/port_allocator.py", line 80, in probe_tcp
    sock.bind((bind_host, port))
OverflowError: bind(): port must be 0-65535.
```

**Diagnosis / Possible Cause**

`controller_api_port` is the listening port of the Controller management plane, defaulting to `1026`, and normally does not need to be modified. When it is set to a value outside the TCP port range (for example `99999`), the Controller process exits at the port binding stage.

```json
"motor_controller_config": {
  "api_config": {
    "controller_api_port": 99999
  }
}
```

**Solution**

Change `controller_api_port` back to a valid port (default `1026`) and redeploy.

<a id="control-plane-coordinator-startup"></a>

### Coordinator Startup Failure

**Symptom**

The K8s query of Pods shows that only the Coordinator is abnormal, while the Controller and engine remain 1/1:

```bash
[root@node-1 user]# kubectl get pods -A -owide | grep mindie-motor
mindie-motor                mindie-motor-controller-86bbf8f8-xxxxx      1/1     Running            0               5m15s   192.168.1.20   node-2             <none>           <none>
mindie-motor                mindie-motor-coordinator-847764c579-xxxxx   0/1     CrashLoopBackOff   5 (35s ago)     5m14s   192.168.1.21   node-2             <none>           <none>
mindie-motor                vllm-d0-67b88d9d74-xxxxx                    1/1     Running            0               5m14s   192.168.1.22   node-3             <none>           <none>
mindie-motor                vllm-p0-bb66b56f-xxxxx                      1/1     Running            0               5m14s   192.168.1.23   node-3             <none>           <none>
```

The Coordinator log in showlog prints:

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

**Diagnosis / Possible Cause**

`coordinator_api_infer_port` is the listening port of the Coordinator inference plane, defaulting to `1025`, and normally does not need to be modified. When it is set to a value outside the TCP port range (for example `99999`), the Coordinator exits at the configuration validation stage (unlike the Controller, which exits at the port binding stage).

```json
"motor_coordinator_config": {
  "api_config": {
    "coordinator_api_infer_port": 99999
  }
}
```

**Solution**

Change `coordinator_api_infer_port` back to a valid port (default `1025`) and redeploy.

<a id="control-plane-endpoint-readiness"></a>

### Readiness Failure in Large EP / Multiple Endpoint Scenarios

**Symptom**

The K8s query of Pods shows all 1/1; the status code is not representative:

```bash
[root@node-1 user]# kubectl get pods -A -owide | grep mindie-motor
mindie-motor             mindie-motor-controller-85757d5469-xxxxx    1/1     Running            0              4m44s   192.168.1.20   node-2             <none>           <none>
mindie-motor             mindie-motor-coordinator-7b459ddb89-xxxxx   1/1     Running            0              4m43s   192.168.1.21   node-2             <none>           <none>
mindie-motor             vllm-d0-7466b6999f-xxxxx                    1/1     Running            0              4m43s   192.168.1.22   node-3             <none>           <none>
mindie-motor             vllm-p0-7b856f59f8-xxxxx                    1/1     Running            0              4m43s   192.168.1.23   node-3             <none>           <none>
```

The engine node log in showlog prints an ERROR but still continues to start; `Device Count` / `Endpoint Count` are 0, the Port Matrix has no NativeEngine business port, and it may still show `Register success` afterward:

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

vLLM is not started. The inference request curl does not succeed:

```bash
[root@node-1]# curl http://192.168.1.1:30101/v1/completions -H "Content-Type: application/json" -d '{"model":"qwen","prompt":"who are you?","max_tokens":32}'

{"error":{"message":"Service is not available","type":"Service Unavailable","param":null,"code":503}}
```

**Diagnosis / Possible Cause**

Multiple Endpoints require that the card count is not less than the device count per DP (`device_num >= devices_per_dp`, where `devices_per_dp = TP × PP × PCP`). On a 1P1D setup, when `tensor_parallel_size` is set larger than `p_pod_npu_num` / `d_pod_npu_num` (for example, 1 card with TP=2), the NodeManager does not exit; it only sets device/endpoint to 0, and vLLM cannot be started. A complete multi-card large EP also requires the corresponding scale; this item is the same validation observed at a small scale.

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

Change `tensor_parallel_size` back to match the card count (`1` in this environment) and redeploy.

<a id="control-plane-prefill-readiness"></a>

### Readiness / Liveness Probes False for a Long Time and Repeated 503s

**Symptom**

Under PD disaggregation, the Coordinator needs both an available Prefill and Decode at the same time. When only the Prefill is misconfigured (Decode stays normal), not all engine Pods CrashLoop: D remains 1/1, while P repeatedly exits. The Coordinator process also remains 1/1 (`/readiness` may still return HTTP 200 when there are no instances), but inference returns 503.

The K8s query of Pods shows that only P is abnormal, while D and the control plane remain 1/1. At the moment of restart, Terminating may overlap with Pending:

```bash
[root@node-1 user]# kubectl get pods -A -owide | grep mindie-motor
mindie-motor             mindie-motor-controller-66666898bb-xxxxx    1/1     Running            0              86s     192.168.1.20   node-2             <none>           <none>
mindie-motor             mindie-motor-coordinator-7754c9c4f6-xxxxx   1/1     Running            0              86s     192.168.1.21   node-2             <none>           <none>
mindie-motor             vllm-d0-65bf54dcd7-xxxxx                    1/1     Running            0              85s     192.168.1.22   node-3             <none>           <none>
mindie-motor             vllm-p0-7cd465bd7d-xxxxx                    0/1     Pending            0              5s      <none>           <none>                  <none>           <none>
mindie-motor             vllm-p0-7cd465bd7d-xxxxx                    1/1     Terminating        1 (76s ago)    57s     192.168.1.23   node-3             <none>           <none>
```

The engine Pod has no readiness probe by default; after P is started, its status code becomes 1/1 again, so do not look only at Running. Compare the AGE: P is noticeably shorter than D and the control plane, indicating that it has just restarted.

```bash
[root@node-1 user]# kubectl get pods -A -owide | grep mindie-motor
mindie-motor             mindie-motor-controller-66666898bb-xxxxx    1/1     Running            0              2m56s   192.168.1.20   node-2             <none>           <none>
mindie-motor             mindie-motor-coordinator-7754c9c4f6-xxxxx   1/1     Running            0              2m56s   192.168.1.21   node-2             <none>           <none>
mindie-motor             vllm-d0-65bf54dcd7-xxxxx                    1/1     Running            0              2m55s   192.168.1.22   node-3             <none>           <none>
mindie-motor             vllm-p0-7cd465bd7d-xxxxx                    1/1     Running            0              41s     192.168.1.23   node-3             <none>           <none>
```

The P node showlog is the same as that of "NodeManager startup failure", with the role prefill:

```output
Current node role: ROLE=prefill
(MainProcess pid=250) ERROR 08-28 21:42:40 [config][config_utils.py:434] Configuration validation failed:
(MainProcess pid=250) ERROR 08-28 21:42:40 [config][config_utils.py:434]   - log_level must be one of: DEBUG, INFO, WARNING, ERROR
ValueError: Configuration validation failed:
  - log_level must be one of: DEBUG, INFO, WARNING, ERROR
```

The coordinator showlog may have no ERROR at all. The inference request returns 503:

```bash
[root@node-1]# curl http://192.168.1.1:30101/v1/completions -H "Content-Type: application/json" -d '{"model":"qwen","prompt":"who are you?","max_tokens":32}'

{"error":{"message":"Service is not available","type":"Service Unavailable","param":null,"code":503}}
```

**Diagnosis / Possible Cause**

This is the same 503 as in "Registration with the Controller fails": in both cases the Coordinator does not have a complete set of serviceable instances. The difference is that here D is already up and only P fails. This can be reproduced by setting only the Prefill `log_level` to an invalid value:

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

Change the Prefill `log_level` back to `INFO` (or delete that `motor_nodemanger_config`) and redeploy.

<a id="control-plane-node-manager-startup"></a>

### NodeManager Startup Failure

**Symptom**

The K8s query of Pods shows that the Controller and Coordinator remain 1/1, while the engine Pod repeatedly exits. At the captured restart moment, Terminating may overlap with Pending; the engine has no readiness probe, and may show 1/1 again after a while. In this case, look at AGE / RESTARTS, not just the status code.

```bash
[root@node-1 user]# kubectl get pods -A -owide | grep mindie-motor
mindie-motor             mindie-motor-controller-79f9fb77d6-xxxxx   1/1     Running            0              2m20s   192.168.1.20   node-2             <none>           <none>
mindie-motor             mindie-motor-coordinator-ccb94b47c-xxxxx   1/1     Running            0              2m19s   192.168.1.21   node-2             <none>           <none>
mindie-motor             vllm-d0-7947df56cf-xxxxx                   1/1     Terminating        1 (77s ago)    57s     192.168.1.22   node-3             <none>           <none>
mindie-motor             vllm-d0-7947df56cf-xxxxx                   0/1     Pending            0              5s      <none>           <none>                  <none>           <none>
mindie-motor             vllm-p0-74b8bddd94-xxxxx                   1/1     Terminating        1 (77s ago)    58s     192.168.1.23   node-3             <none>           <none>
mindie-motor             vllm-p0-74b8bddd94-xxxxx                   0/1     Pending            0              5s      <none>           <none>                  <none>           <none>
```

The engine node (NodeManager) log in showlog prints:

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

**Diagnosis / Possible Cause**

The valid values of `log_level` are `DEBUG`, `INFO`, `WARNING`, and `ERROR`, with the default `INFO`; it normally does not need to be modified. When it is set to an invalid value (for example `FOO`), the NodeManager exits at the configuration validation stage. This field is written in the `motor_nodemanger_config` under the P/D engine configuration (note the key spelling).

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

Change `log_level` back to a valid value (default `INFO`), or delete that configuration in `motor_nodemanger_config` and redeploy.

<a id="control-plane-controller-registration"></a>

### Registration with the Controller Fails

**Symptom**

The K8s query of Pods shows all 1/1. The engine Pod has no readiness probe by default; `1/1` only means the container is running, not that the instance is registered or that inference is available.

```bash
[root@node-1 user]# kubectl get pods -A -owide | grep mindie-motor
mindie-motor             mindie-motor-controller-7787454458-xxxxx    1/1     Running            0              6m51s   192.168.1.20   node-2             <none>           <none>
mindie-motor             mindie-motor-coordinator-7f9b687f98-xxxxx   1/1     Running            0              6m51s   192.168.1.21   node-2             <none>           <none>
mindie-motor             vllm-d0-f5bc4694-xxxxx                      1/1     Running            0              6m50s   192.168.1.22   node-3             <none>           <none>
mindie-motor             vllm-p0-777dd6c7d-xxxxx                     1/1     Running            0              6m50s   192.168.1.23   node-3             <none>           <none>
```

The deployment UI keeps waiting for the engine to be ready, and the progress no longer increases:

```output
━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━
  Waiting for pod running: [2/2]
━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━
[vllm-d0-f5bc4694-xxxxx], line:[409], err:[94][_____]:  10%|█████▊                                                    | 10/100
[vllm-p0-777dd6c7d-xxxxx], line:[409], err:[94][_____]:  10%|█████▋                                                   | 10/100
```

The coordinator showlog may have no ERROR at all. The inference request returns 503:

```bash
[root@node-1]# curl http://192.168.1.1:30101/v1/completions -H "Content-Type: application/json" -d '{"model":"qwen","prompt":"who are you?","max_tokens":32}'

{"error":{"message":"Service is not available","type":"Service Unavailable","param":null,"code":503}}
```

**Diagnosis / Possible Cause**

`controller_api_dns` is the address used by the NodeManager / Coordinator to access the Controller. In K8s deployment, the Deployer injects the actual Service name, and it normally does not need to be changed in user_config. When it is set to a non-existent name, the processes usually still start, but the scheduling side cannot obtain available P/D instances. `Service is not available` means the Coordinator currently has no available P/D instances; do not search for ERROR only in the coordinator log.

```json
"motor_controller_config": {
  "api_config": {
    "controller_api_port": 1026,
    "controller_api_dns": "not-exist.invalid"
  }
}
```

**Solution**

Remove the incorrect `controller_api_dns` (or change it back to the actual Controller Service name in the cluster) and redeploy.

## Inference Engine Deployment Failures

<a id="inference-engine-a5-ub-library"></a>

### UB Library Load Failure in the A5 Container

**Symptom**

When the A5 inference container starts, the UB library fails to load, and the log reports `GLIBC_x.y not found`.

**Diagnosis / Possible Cause**

Run `ldd --version` on the host that runs the A5 inference container, check the glibc version in the first line of the output, and compare it with the base system version of the MindIE Motor A5 official image used:

| Image type | glibc version |
| --- | --- |
| `a5-ubuntu22.04` | 2.35 |
| `a5-openeuler24.03` | 2.38 |

If the host glibc version is higher than the version inside the container, combine the library path in the log and `GLIBC_x.y not found` to confirm whether a UB userspace library mounted from the host into the container depends on a glibc version that the container does not provide.

**Solution**
**Option 1: (recommended) Adjust the host environment.** Use a supported host OS and matching UB driver so that the host glibc version is not higher than the version inside the container, and confirm that the mounted UB library can be loaded by the glibc inside the container.

**Option 2: Install UB dependencies inside the container.**

First prepare the inference image. The UB userspace components inside the image should be compatible with the host's UB kernel driver. If the image does not yet integrate UB dependencies, refer to [Container Base Image UMDK Integration Installation Guide](https://www.hiascend.com/document/detail/en/mindcluster/latest/clustersched/dlug/docs/en/scheduling/07_references/02_common_operations.md#%E5%AE%B9%E5%99%A8%E5%9F%BA%E7%A1%80%E9%95%9C%E5%83%8F%E9%9B%86%E6%88%90umdk%E5%AE%89%E8%A3%85%E6%8C%87%E5%AF%BC) to integrate the matching components into the image.

- **Kubernetes deployment**
  1. In the YAML template, append the following environment variable to the `spec.template.spec.containers[name=mindie-server].env` list for each inference role:

     ```yaml
     - name: ASCEND_UB_DRV_MOUNT
       value: "False"
     ```

  2. Switch the inference image in the deployment configuration to the image with UB dependencies already integrated, and then run the original Kubernetes deployment command so that the modified template and image take effect together.

- **Docker-only deployment**
  1. Before running `docker_deploy.py --start` on the host, edit `examples/deployer/lib/constant.py` and add `-e ASCEND_UB_DRV_MOUNT=False` to the [`ENTER_DOCKER_RUN_A5`](https://gitcode.com/Ascend/MindIE-Motor/blob/caa8cc613d61e5851a53c4cf0e814aa9f73fb7ed/examples/deployer/lib/constant.py#L576) template used by the inference container. If you use A5 Pod16, modify [`ENTER_DOCKER_RUN_A5_POD16`](https://gitcode.com/Ascend/MindIE-Motor/blob/caa8cc613d61e5851a53c4cf0e814aa9f73fb7ed/examples/deployer/lib/constant.py#L616) instead. Taking the A5 template as an example, add a new line below the first line of `docker run`:

     ```python
     ENTER_DOCKER_RUN_A5 = """docker run -it --name "$NAME" -u root \\
         -e ASCEND_UB_DRV_MOUNT=False \\
     ```

  2. Change `motor_deploy_config.image_name` to the image with UB dependencies already integrated, and then run the original `docker_deploy.py --start` command on the host; the deployment script starts the inference container using the modified template.

<a id="inference-engine-invalid-model-path"></a>

### user_config Category: Incorrect Weight Path

**Symptom**

When the model weight path in user_config is wrong, the Deployer can still start the Pod; the failure appears in the engine node showlog.

For example, the correct path is `/correct_weight_path/ExampleModel-70B-Instruct`, but it is mistakenly written as `/wrong_weight_path/ExampleModel-70B-Instruct`.

The P node showlog prints:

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
(NodeManager pid=237) ERROR 08-27 16:19:41 [node_manager][heartbeat_manager.py:380] Reached 5 consecutive abnormal heartbeats, setting suicide flag for main to handle...
(NodeManager pid=237) INFO 08-27 16:19:47 [__main__][main.py:40] exit_code: -1
```

**Diagnosis / Possible Cause**

The `model` path is not a weight directory that actually exists on the machine; vLLM fails to parse it as a Hugging Face repo id and exits, and the NodeManager commits suicide after heartbeat failures.

**Solution**

Check the `model` path of prefill/decode in user_config and change it to a weight directory that actually exists on the machine.
