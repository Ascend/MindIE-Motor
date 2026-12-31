# Slurm Deployment

This document describes how to deploy MindIE Motor on a Slurm cluster. The complete process includes preparing cluster software, configuring NPU resources, verifying the Slurm cluster, and starting the Motor service using `examples/deployer/slurm_deploy.py`.

## Deployment Process

```text
Environment preparation → Slurm/NPU configuration → Cluster verification → Motor configuration → Job submission → Inference verification
```

| Phase | Document | Main Content |
|------|------|----------|
| 1 | [Environment Preparation](./environment_preparation.md) | Install Slurm and Apptainer, and configure Munge, NPU GRES, and cgroup. |
| 2 | [Service Deployment](./service_deployment.md) | Use `examples/deployer/slurm_deploy.py` to submit and stop service jobs, and use `squeue` and `scontrol` to view jobs. |

## Node Roles

| Node | Slurm Service | Main Responsibilities |
|------|------------|----------|
| Controller node | slurmctld | Manages the cluster status and schedules jobs. |
| Compute node | slurmd | Executes jobs and provides NPU resources. |

When the controller node participates in computing, it also needs to run `slurmd` and be configured as a compute node in `slurm.conf`.

## Prerequisites

- The operating system is EulerOS, openEuler, or the RHEL series (AArch64).
- All nodes can access each other through host names or DNS resolution.
- All compute nodes can access the `.sif` image, model weights, and deployment directory at the same path.
- You have root permissions on the nodes and can distribute configuration files and the Munge key between nodes.
