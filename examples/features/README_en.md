# MindIE Motor Feature Examples Overview

`examples/features/` collects executable examples of MindIE Motor's deployment, O&M, and security capabilities. Read the README of the corresponding directory first, then choose examples per your actual deployment form; examples involving Kubernetes, Docker, or Ascend NPUs should be validated in the target environment before production use.

## HTTP and Secure Access

- [API Key generation and usage](http/api_key/README_en.md): use `generate_api_key.py` to generate plaintext and encrypted keys, and configure the Coordinator's API Key validation.
- [HTTPS/TLS encrypted communication](http/enable_tls/README_en.md): generate the CA and server certificates, configure the TLS environment variables, and wire the certificate paths into the service configuration.
- [HTTP overload control](http/overload_control/README_en.md): configure request matching, QPS rate limiting, and concurrency protection through OLC.
- [Service rate limiting configuration](../../docs/zh/user_guide/features/fault_tolerance/rate_limiting.md): the Coordinator inference plane's global token bucket and OLC configuration.

## Observability and Fault Tolerance

- [Observability one-click stack](observability/stack/README_en.md): complete metrics, log, and trace observability with Prometheus, Grafana, Tempo, and the OTel Collector; start from `launch.sh --minimal`.
- [Kubernetes metrics collection](observability/k8s/README_en.md): integrate metrics through the Prometheus Operator's ServiceMonitor or scrape annotations, and see the HPA integration.
- [CCAE Reporter integration and configuration](../../docs/zh/user_guide/api/observability_interface.md): configure CCAE Reporter to report alerts, logs, instance information, and Metrics to CCAE.
- [RAS Monitor](fault_tolerance/ras_monitor/README_en.md): monitor the health of large-EP services and perform fault re-pull in supported Kubernetes deployments; for the Docker-only scenario, use `--coordinator-ip` per the documentation.

## Permissions and Data Security

- [Pod permissions and seccomp](pod_permission_guide/README_en.md): describes the three seccomp profiles `Unconfined`, `RuntimeDefault`, and `Localhost`, and how to troubleshoot `clone3` compatibility.
- [Secure H2D](security/secure_h2d/README_en.md): prepare the KMS socket, driver devices, and secure encryption dependencies, and enable the secure H2D data path.

## Inference and Scheduling

- [Agentic context parallelism](agentic/README_en.md): configure, start, and verify single-node and cross-node Prefill Context Parallel, distributing the prefill computation of long texts across multiple NPU cards.

## Selection Advice

1. To protect HTTP interfaces, read API Key first, then add TLS per the deployment environment.
2. To view metrics or traces, start the Observability one-click stack first, then extend with CCAE Reporter or the Grafana guide.
3. To improve fault self-healing, confirm the cluster and NPU prerequisites first, then deploy RAS Monitor.
4. When container thread creation or syscall interception issues occur, check the seccomp profiles in the Pod permissions documentation first.

The commands, ports, configuration fields, and prerequisites of each example are subject to the README in the corresponding directory and the current repository implementation.
