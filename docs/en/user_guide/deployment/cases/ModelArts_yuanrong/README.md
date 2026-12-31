# Introduction

This project implements the large-EP deployment solution for GLM5 series models based on the ModelArts platform. It supports inference-service-level KV cache pooled caching, intra-EP-instance affinity scheduling (DP-domain granularity), and EP-instance-level fault recovery, ensuring high-performance and highly reliable large model inference services.

## Main Features

- **Deployment form**: an Atlas 800I A2 inference server 8-machine large-EP cluster
- **Instance gateway**: MindIE Motor
  - Supports node KV cache affinity scheduling
  - Load balancing scheduling
- **KV Cache multi-level caching**: yuanrong
  - Supports L2-level (DDR) KV cache caching
  - Cross-large-EP cache pooling through global ETCD
- **Reliability and availability**
  - Automatic deployment on ModelArts
  - Large-EP-instance-level rescheduling recovery

## File Directory

```txt
.
├── ModelArts_GLM5_yuanrong_Motor_8Node_BigEP_Deployment_Guide.md # Solution deployment and test guide document
└── auto_deployment_scripts/ # MA automated deployment script code
    ├── start.sh # MA unified startup script
    ├── Motor/ # Motor startup deployment scripts
    │   ├── prepare.sh
    │   └── start_motor.sh
    ├── yuanrong/ # yuanrong startup deployment scripts
    │   ├── start_base_env.sh
    │   ├── start_base_yr_etcd_pool.sh
    │   ├── start_base_yr_etcd_singleton.sh
    │   ├── start_etcd.sh
    │   └── start_yr_worker.sh
    ├── etcd/ # etcd pooling startup script
    │   └── etcd-all.yaml
    ├── health_check/ # MA health check scripts (readiness probe, liveness probe)
    │   ├── vllm_probe.py
    │   ├── vllm_probe_yr.py
    │   └── utils.sh
    └── vLLM_performance_test_scripts/ # Performance and long-term stability automated test project
        └── vLLM_bench_template.sh
```
