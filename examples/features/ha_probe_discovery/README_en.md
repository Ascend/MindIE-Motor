# Docker-Only Active/Standby Configuration Example

[`user_config.json`](user_config.json) demonstrates the Controller's and Coordinator's candidate IPs, the active/standby switches, and the multi-node ETCD configuration. It is a feature configuration fragment, does not contain the complete model and engine configuration, and cannot start an inference service on its own.

To use it, merge the fragment into an existing complete `user_config.json` field by field, keeping the original model, engine, image, and resource configuration; do not replace the whole file. Replace the Controller and Coordinator IPs, ETCD addresses, and ports in the example with the actual environment values.

The example does not enable ETCD TLS, so no certificates or private keys are needed. If the environment requires TLS, add the configuration per the deployment guide.

- [Deployment guide](../../../docs/zh/user_guide/deployment/docker/ha.md): configuration distribution, optional TLS configuration, startup, and active/standby switchover verification.
- [Configuration reference](../../../docs/zh/user_guide/configuration/config_reference.md#service-discovery-config): default values and constraints of the candidate IPs, ports, and probing parameters; for the ETCD fields, see the [ETCD configuration rules](../../../docs/zh/user_guide/configuration/config_reference.md#etcd-addresses).
