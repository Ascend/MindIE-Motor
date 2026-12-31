# MindIE Motor ras_monitor Health Monitoring Script Deployment Guide

## Overview

**MindIE Motor** provides the reference script **ras_monitor** for monitoring the health of large-EP services. The script initiates inference probing based on metric results, and starts fault handling after consecutive probing failures reach the retry limit. This document provides a deployment example of **ras_monitor**.

Scope:

- Applicable machines: Atlas 800I A2 inference server, Atlas 800I A3 SuperPoD server, Ascend 950PR&950DT products
- Applicable scenarios: large-EP failures such as hangs where the service is unavailable and cannot self-recover
- Deployment forms: Kubernetes or **Docker-only (no K8s)**. Docker-only cannot rely on `kubectl get pods` and must add `--coordinator-ip` to the startup command; the ports are still read from `user_config.json`.

## Prepare Software or Data

### Prerequisites

- **Hardware**: Atlas 800I A2 inference server, Atlas 800I A3 SuperPoD server, or Ascend 950PR&950DT products
- **Software**:
  - NPU driver and firmware installed (`npu-smi info` displays normally)
  - Python 3 and the third-party library `urllib3` installed (`examples/deployer/requirements.txt` does not include `urllib3`; verify with `python3 -c "import urllib3"`)
  - Kubernetes deployment scenario: the Kubernetes cluster is ready (`kubectl get nodes`), and the `examples/deployer/` directory with its dependencies and same-directory scripts (`deploy.py`, `delete.sh`, `show_log.sh`) is prepared; see the [Deployer deployment instructions](../../../deployer/README_en.md)
  - Docker-only deployment scenario: Docker is installed and running (`docker ps`), the MindIE Motor service containers are started, and the Coordinator port is reachable over the network

### Obtain the ras_monitor Script and Its Dependencies

Obtain the latest `ras_monitor.py` script from the repository directory [ras_monitor.py](./ras_monitor.py).

## Deployment Steps

1. Log in to the deployment node, copy or upload the `ras_monitor.py` obtained in **Prepare Software or Data** to the `examples/deployer/` path, and switch into that directory:

    ```bash
    cp examples/features/fault_tolerance/ras_monitor/ras_monitor.py examples/deployer/
    cd examples/deployer
    ```

    The Docker-only scenario does not depend on the scripts in `examples/deployer/`; `ras_monitor.py` can also be run directly in any directory that can read the target `user_config.json`.

2. Run the following command to start the `ras_monitor` script for background monitoring:

    Kubernetes deployment scenario:

    ```bash
    nohup python3 ras_monitor.py --config_dir ../../model_configs/vllm > ras_monitor_result.txt 2>&1 &
    ```

    When multiple services with the `motor.mindie.io/service` label are deployed in the same namespace, specify the `serviceN` to monitor with `--service` (an error and exit occur when it is unspecified and multiple services exist; the re-pull deletes and re-pulls only that service); see [deploying multiple services in one namespace](../../../../docs/zh/user_guide/deployment/k8s/multi_service.md):

    ```bash
    nohup python3 ras_monitor.py --config_dir ../../model_configs/vllm --service service1 > ras_monitor_result.txt 2>&1 &
    ```

    Docker-only deployment scenario:

    ```bash
    nohup python3 ras_monitor.py --config_dir ../../model_configs/vllm --coordinator-ip <Coordinator IP> > ras_monitor_result.txt 2>&1 &
    ```

    `--config_dir` must point to the configuration directory used by the original service deployment; the user must ensure the configuration files in it are correct and consistent with the original deployment.

    Fill `--coordinator-ip` with a valid host IP (IPv4 or IPv6) of the machine running the Coordinator container. An invalid address exits with an error immediately, without entering the liveness wait. After the Docker scenario confirms a service anomaly, ras_monitor writes the observation to the log and exits, without invoking the K8s delete/deploy re-pull.

3. Check the monitoring log to confirm the script has entered periodic monitoring; stop it by PID if needed:

    ```bash
    tail -f ras_monitor_result.txt
    ```

    After a normal start, the logs show `Service <namespace or serviceN> is deployed!!!` (Kubernetes mode), `MindIE MS Coordinator is ready!!!`, and `Start to monitor service, getting metrics with interval 300s...` in order. To stop monitoring manually, run:

    ```bash
    pgrep -af ras_monitor.py
    kill <PID>
    ```

In an RBG deployment (`deploy_mode: rbg`), the re-pull after ras_monitor determines a fault still runs the legacy `delete.sh`, then calls
`deploy.py`. The legacy script deletes resources by the local YAML and depends on local deployment outputs; it does not use the RBG-specific cleanup flow and lacks
that flow's cleanup order and data PVC retention semantics, so it is not the recommended recovery entry for RBG.

A whole-group RBG redeployment should first delete through the TUI, or run
`MOTOR_DEPLOY_MODE=rbg bash examples/cloud_native_deploy/cleanup.sh <namespace>` to complete the cleanup, then deploy per the original
configuration; see [RBG configuration update and cleanup](../../../deployer/lib/rbg/README_en.md#configuration-update-and-cleanup).
`kubectl delete pod` only deletes and rebuilds the target Pod and cannot guarantee restarting the whole multi-Pod engine instance; for a full instance rebuild, operate on
the corresponding `RoleInstance`. The default `RecreateRoleInstanceOnPodRestart` is used for the linked instance rebuild on Pod failures or abnormal container restarts,
and Decode/Union meeting the DP downgrade conditions default to `None`.

## Notes

### Parameter Notes

Since ras_monitor invokes `deploy.py` for the service re-pull after a fault persists for a while, the input parameters of ras_monitor in step 2 above should stay consistent with the input parameters of the `deploy.py` script used at service startup, otherwise the re-pull may fail. In the Kubernetes scenario, when `--config_dir` is not provided, both `--user_config_path` and `--env_config_path` must be specified.
For the detailed parameters of `deploy.py`, see the [Deployer deployment instructions](../../../deployer/README_en.md).

During an automatic re-pull, ras_monitor checks whether `deploy.py` supports `--skip-check` and appends it automatically when supported. The first manual start should still prepare the configuration per the [pre-deployment security pre-check](../../../../docs/zh/user_guide/deployment/k8s/README.md#deployment-security-precheck).

### Miscellaneous

1. As ras_monitor is positioned as the health companion of large EP and is decoupled from the large-EP startup script deploy.py: if ras_monitor starts first, the user must manually run `python3 deploy.py --config_dir ../../model_configs/vllm` in the `examples/deployer` directory (or specify the configuration files with `--user_config_path` and `--env_config_path`) to start the service before ras_monitor enters the monitoring flow; otherwise it keeps waiting for the service to start and become ready.

   If the security pre-check prompt appears on the first start, see the [pre-deployment security pre-check](../../../../docs/zh/user_guide/deployment/k8s/README.md#deployment-security-precheck). Only when reusing the existing configuration in an isolated test environment is required, append `--skip-check` to the end of the manually executed `deploy.py` command.

2. If the customer needs to change the configuration while ras_monitor is monitoring: if the customer runs `bash delete.sh` to delete the service without terminating the ras_monitor process, ras_monitor, being an automation script, may misjudge the service as abnormal and perform a re-pull. Therefore, manually stopping the ras_monitor process before running `bash delete.sh` is recommended to prevent an accidental restart.

3. If a NodePort conflict occurs when the service is first started, ras_monitor runs silently in the background, and the re-pull hangs or dies directly, unable to start the service. Manually change `coordinator_infer_node_port`, `coordinator_obs_node_port`, and `controller_observability_node_port` under `motor_deploy_config` in `user_config.json` to ports unused in the cluster (range `30000-32767`) before deploying.

4. When HTTPS/TLS is enabled, `ras_monitor.py` reads `ca.pem`, `cert.pem`, and `cert.key.pem` from `./security/` in the current working directory (permissions no more than `600`), and interactively asks for the certificate passphrase at startup; do not start it non-interactively with `nohup ... &`. The TLS switch applies uniformly to the inference ports (`infer_tls_config`) and the management and observability ports (`mgmt_tls_config`), and the TLS state of the two port classes must be consistent.

## Related Documents

- [MindIE Motor project home](../../../../README_en.md)
- [Feature examples overview](../../README_en.md)
- [Reliability capability design overview](../../../../docs/en/design/fault_tolerance/overview.md)
- [Deployer deployment instructions](../../../deployer/README_en.md)
- [Deploying multiple services in one namespace](../../../../docs/zh/user_guide/deployment/k8s/multi_service.md)
- [RBG configuration update and cleanup](../../../deployer/lib/rbg/README_en.md#configuration-update-and-cleanup)
