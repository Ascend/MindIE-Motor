# PD Disaggregation

## Feature Introduction

PD disaggregation (Prefill & Decode disaggregation) deploys the two phases of large language model inference to different instances, letting each phase run independently according to its own resource profile.

- **Prefill (P)**: performs one complete forward computation on the input prompt, generating the sequence's KV Cache. This phase is compute-intensive and runs once per new request.
- **Decode (D)**: receives the KV Cache from P and generates subsequent tokens step by step. The per-step compute is small, but it repeats until generation ends, mainly consuming memory bandwidth.

With PD colocation, P and D share one card, and a new request's Prefill interrupts the ongoing Decode. After disaggregation, P keeps processing new requests and D keeps outputting tokens, with compute and bandwidth configured per phase, usually achieving higher throughput under the same latency target.

### How It Works

PD-disaggregated scheduling and instance role capabilities in MindIE Motor are orchestrated uniformly by the Coordinator; they are not a switch specific to any engine. When healthy Prefill and Decode instances coexist in the cluster, the Coordinator selects a pair of P/D along the PD-disaggregation path and completes one request per the engine protocol.

The role division of one request is as follows:

![PD-disaggregated request path](../../../../zh/imgs/pd_disaggregation_infer_flow.png)

1. **Entry**: client requests go to the Coordinator only. The Controller handles instance registration, health detection, and lifecycle management, and does not participate in per-request forwarding.
2. **Routing**: the Coordinator selects a pair of Prefill and Decode instances based on the currently available instance roles.
3. **Prefill**: the Prefill instance performs the complete forward computation on the prompt, generating the sequence's KV Cache.
4. **KV transfer**: the KV Cache from Prefill to Decode is transferred by the engine-side Connector. The Coordinator only selects the instances and injects the handshake metadata, without carrying the KV data.
5. **Decode**: the Decode instance decodes token by token, and the result is returned to the client through the Coordinator.

### Feature Benefits

- **Per-phase resource configuration**: Prefill is compute-heavy and Decode is bandwidth-heavy, so card types and parallelism can be chosen per role, for example deploying Prefill on PR and Decode on DT.
- **Higher throughput**: Prefill keeps receiving new requests while Decode keeps decoding existing ones; the two no longer contend for the same pipeline.
- **More controllable latency**: in high-concurrency scenarios, the queuing caused by Prefill interrupting Decode is avoided.

### Constraints and Limitations

| Constraint dimension | Requirement |
|----------|------|
| Hardware | <ul><li>Atlas 800I A2 inference server</li><li>Atlas 800I A3 SuperPoD server</li><li>Ascend 950PR&950DT products, for example<ul><li>Atlas 850 SuperPoD (Air-Cooled)</li><li>Atlas 850E SuperPoD (Air-Cooled)</li><li>Atlas 950 SuperPoD (Liquid-Cooled)</li><li>Atlas 950 SuperPoD FlexE (Liquid-Cooled)</li></ul></li></ul> |
| Deployment scenarios | Both K8s and Docker deployment forms are supported. |
| Engines | vLLM and SGLang are supported. |
| Feature exclusivity | <ul><li>K8s deployment supports all features of the current repository.</li><li>Docker-only supports only whole-service-level RAS monitoring, simulated-inference health probing, engine re-pull, PD-disaggregation-to-colocation fallback, D2D weight direct transfer, fault request rescheduling, fault instance circuit breaking, precision anomaly detection, and other RAS features.</li></ul> |
| Software dependencies | <ul><li>K8s deployment depends on Ascend HDK, Docker, Kubernetes, and MindCluster.</li><li>Docker deployment depends on Ascend HDK and Docker.</li></ul> |

## Feature Usage

For PD-disaggregated service deployment and more details, see:

- **K8s**: heavier dependencies, with the full Motor capabilities. RAS (high reliability, high availability) capabilities greatly reduce business losses on software and hardware faults; the excellent request scheduling (KV affinity scheduling + KV Cache pooling management) noticeably improves inference performance. See [PD-disaggregated service deployment](../../../../zh/user_guide/deployment/README.md#k8s-pd-disaggregation).
- **Docker only**: lighter dependencies, with Motor's load balancing capabilities (KV affinity scheduling and pooling), noticeably improving inference performance. KV affinity and pooling require multi-container host deployment; see [Docker-based multi-container PD-disaggregated service deployment](../../../../zh/user_guide/deployment/docker/host/pd_disaggregation_deployment.md). Single-container deployment does not support these two capabilities.
