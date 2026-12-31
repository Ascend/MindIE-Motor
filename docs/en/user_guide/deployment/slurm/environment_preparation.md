# Slurm Cluster Environment Preparation

This document describes how to prepare the Slurm cluster environment for running MindIE Motor, covering Slurm and dependency installation, cluster basic services and resource configuration (slurm.conf, gres.conf, cgroup.conf), service startup and verification, and Apptainer installation. It is intended for cluster deployment and O&M personnel.

## Environment Description

The controller node runs `slurmctld`; compute nodes run `slurmd`. If the controller node participates in computing, it also runs `slurmd`. Replace the following host names, CPUs, memory, and card counts according to the actual environment.

All nodes use the same `/etc/munge/munge.key`, `/etc/slurm/slurm.conf`, `/etc/slurm/gres.conf`, and `/etc/slurm/cgroup.conf`.

## Installing Slurm and Dependencies

### Installing System Dependencies

On all nodes:

```bash
dnf install -y \
    munge munge-libs munge-devel \
    gcc gcc-c++ make rpm-build \
    autoconf automake pkgconf python3 \
    pam-devel readline-devel \
    hwloc hwloc-devel \
    json-c json-c-devel \
    libcurl libcurl-devel \
    openssl openssl-devel \
    mariadb-devel perl-devel
```

### Building and Installing Slurm

Prepare `slurm-25.05.2.tar.bz2` on one machine:

```bash
rpmbuild -ta slurm-25.05.2.tar.bz2
```

`rpmbuild` verifies the build dependencies according to the `BuildRequires` of `slurm.spec`, and aborts with an error when any of them is missing (for example, `error: Failed build dependencies: autoconf is needed by slurm-25.05.2-1.aarch64`). The dependency list in the preceding step already contains `autoconf`, `automake`, `pkgconf`, and `python3`; in addition, confirm that `systemd` and `perl-ExtUtils-MakeMaker` are installed (`perl-devel` does not guarantee coverage of the `perl(ExtUtils::MakeMaker)` virtual dependency).

The RPMs are generated in `/root/rpmbuild/RPMS/$(uname -m)/`.

On the controller node:

```bash
dnf install -y \
    /root/rpmbuild/RPMS/$(uname -m)/slurm-25.05.2-1.$(uname -m).rpm \
    /root/rpmbuild/RPMS/$(uname -m)/slurm-slurmctld-25.05.2-1.$(uname -m).rpm
```

When the controller node participates in computing, also install:

```bash
dnf install -y \
    /root/rpmbuild/RPMS/$(uname -m)/slurm-slurmd-25.05.2-1.$(uname -m).rpm
```

**Distributing to compute nodes:**

On the build node, copy the RPMs required by the compute nodes to `/tmp` of each node (replace the host name with the actual one; you can run this in a loop for multiple nodes):

```bash
ARCH=$(uname -m)
RPMDIR=/root/rpmbuild/RPMS/${ARCH}
NODE=<compute-node>

scp "${RPMDIR}/slurm-25.05.2-1.${ARCH}.rpm" \
    "${RPMDIR}/slurm-slurmd-25.05.2-1.${ARCH}.rpm" \
    "root@${NODE}:/tmp/"
```

**Installing on compute nodes:**

```bash
cd /tmp
dnf install -y \
    slurm-25.05.2-1.$(uname -m).rpm \
    slurm-slurmd-25.05.2-1.$(uname -m).rpm
```

## Configuring Cluster Basic Services

### Creating Users and Directories

On all nodes:

```bash
getent group slurm >/dev/null || groupadd -r slurm

id slurm >/dev/null 2>&1 || \
    useradd -r -g slurm -d /var/lib/slurm -s /sbin/nologin slurm

mkdir -p /etc/slurm /var/spool/slurmctld /var/spool/slurmd /var/log/slurm

chown -R slurm:slurm /var/spool/slurmctld /var/log/slurm
chown -R root:root /var/spool/slurmd
```

### Configuring Munge

On the controller node:

```bash
mungekey --create
chown munge:munge /etc/munge/munge.key
chmod 400 /etc/munge/munge.key
systemctl enable --now munge
```

On the controller node, copy the key to `/tmp` of each compute node:

```bash
NODE=<compute-node>
scp /etc/munge/munge.key "root@${NODE}:/tmp/munge.key"
```

On each compute node:

```bash
systemctl stop munge
cp /tmp/munge.key /etc/munge/munge.key
chown munge:munge /etc/munge/munge.key
chmod 400 /etc/munge/munge.key
systemctl enable --now munge
```

`md5sum /etc/munge/munge.key` must be the same on all nodes.

## Configuring Slurm Resources

### Collecting Node Parameters

On each node running `slurmd`, run `slurmd -C`, and write `CPUs`, `Boards`, `SocketsPerBoard`, `CoresPerSocket`, `ThreadsPerCore`, and `RealMemory` into the `NodeName` line of `slurm.conf`.

NPU quantity and model:

```bash
npu-smi info
ls /dev/davinci[0-9]*
```

`/etc/hosts` (or DNS) must be able to resolve node addresses into the `NodeName` values in `slurm.conf`. For an IPv6 cluster, confirm that both node names and address resolution support IPv6.

### Configuring slurm.conf

All nodes use the same `/etc/slurm/slurm.conf`. The following example uses the **Atlas 800I A2 inference server (8 cards on a single machine)**; for other device models, modify `Gres=npu:` and `gres.conf` according to the actual number of cards:

```text
ClusterName=slurm-cluster
SlurmctldHost=<controller-hostname>

SlurmUser=slurm
SlurmdUser=root

AuthType=auth/munge
CredType=cred/munge

StateSaveLocation=/var/spool/slurmctld
SlurmdSpoolDir=/var/spool/slurmd

SlurmctldPidFile=/var/run/slurmctld.pid
SlurmdPidFile=/var/run/slurmd.pid

SlurmctldLogFile=/var/log/slurm/slurmctld.log
SlurmdLogFile=/var/log/slurm/slurmd.log

SwitchType=switch/none
MpiDefault=none

ProctrackType=proctrack/cgroup
TaskPlugin=task/cgroup,task/affinity

ReturnToService=2

SchedulerType=sched/backfill
SelectType=select/cons_tres
SelectTypeParameters=CR_Core
GresTypes=npu

NodeName=<compute-node-1> CPUs=<cpu-num> Boards=<boards> SocketsPerBoard=<sockets> CoresPerSocket=<cores> ThreadsPerCore=<threads> RealMemory=<memory-mb> Gres=npu:8 State=UNKNOWN
NodeName=<compute-node-2> CPUs=<cpu-num> Boards=<boards> SocketsPerBoard=<sockets> CoresPerSocket=<cores> ThreadsPerCore=<threads> RealMemory=<memory-mb> Gres=npu:8 State=UNKNOWN

# The partition name is only an example. Replace it with the actual Slurm partition name.
PartitionName=<partition-name> Nodes=<compute-node-1>,<compute-node-2> Default=YES MaxTime=INFINITE State=UP
```

`Gres=npu:` must be consistent with the number of cards on the machine. When running `examples/deployer/slurm_deploy.py start`, `--partition` must be set to the actual partition name configured above. When the controller node participates in computing, add its `NodeName` and the partition `Nodes=`.

Synchronize to all compute nodes:

```bash
scp /etc/slurm/slurm.conf root@<compute-node>:/etc/slurm/slurm.conf
```

### Configuring gres.conf

On all nodes, `/etc/slurm/gres.conf` (8 cards):

```text
AutoDetect=off
Name=npu File=/dev/davinci[0-7]
```

When the number of cards is not 8, modify the range and the node line `Gres=npu:` accordingly.

### Configuring cgroup.conf

On all nodes, `/etc/slurm/cgroup.conf` (cgroup v1):

```text
CgroupPlugin=cgroup/v1
ConstrainDevices=yes
ConstrainCores=no
ConstrainRAMSpace=no
ConstrainSwapSpace=no
```

For a cgroup v2 environment, change `CgroupPlugin` to `cgroup/v2`.

### Configuring NPU Device Permissions

On all compute nodes:

```bash
usermod -aG HwHiAiUser slurm
chmod 666 /dev/davinci[0-9]*
```

`/etc/udev/rules.d/99-davinci-slurm.rules`:

```text
KERNEL=="davinci[0-9]*", MODE="0666"
```

```bash
udevadm control --reload
udevadm trigger
```

## Startup and Verification

### Starting Slurm Services

On the controller node:

```bash
systemctl enable --now slurmctld
```

When the controller node participates in computing, and on all compute nodes:

```bash
systemctl enable --now slurmd
```

After modifying the configuration: first run `systemctl restart slurmctld`, and then run `systemctl restart slurmd` on each node.

### Verifying the Cluster Status

Run the following commands on the controller node to check the service and resource statuses item by item:

```bash
scontrol ping
sinfo
sinfo -N -o "%N %G %T %P"
srun -N <node-count> -n <node-count> --ntasks-per-node=1 hostname
srun -N 1 -p <partition-name> --gres=npu:8 hostname
```

Expected result: `slurmctld` is normal; the configured partitions are available; GRES is `npu:<card-count>`; nodes are `idle`.

```bash
squeue
scontrol show job <job-id>
journalctl -u slurmctld -n 100 --no-pager
journalctl -u slurmd -n 100 --no-pager
```

## Installing Apptainer

The Motor service runs as an Apptainer container. You are advised to install Apptainer 1.3.6 after the Slurm cluster verification passes, and distribute the same version to all nodes participating in scheduling.

On the build node:

```bash
dnf groupinstall -y "Development Tools"

dnf install -y \
    rpm-build golang libseccomp-devel libtalloc-devel \
    libattr-devel protobuf-c-devel fuse3-devel \
    lzo-devel lz4-devel fakeroot cryptsetup wget git

cd /root
VERSION=1.3.6
wget https://github.com/apptainer/apptainer/releases/download/v${VERSION}/apptainer-${VERSION}.tar.gz

tar xvf apptainer-${VERSION}.tar.gz apptainer-${VERSION}/scripts
tar xvf apptainer-${VERSION}.tar.gz apptainer-${VERSION}/dist/rpm
cd apptainer-${VERSION}
./scripts/download-dependencies ..
cd ..
rm -rf apptainer-${VERSION}

rpmbuild -tb apptainer-${VERSION}.tar.gz
dnf install -y /root/rpmbuild/RPMS/$(uname -m)/apptainer-1.3.6-1.$(uname -m).rpm
apptainer version
```

Use the non-SUID package `apptainer-1.3.6-1.<arch>.rpm`. After distributing the RPM to the other Slurm nodes and installing it:

```bash
srun -N <node-count> -n <node-count> --ntasks-per-node=1 \
    bash -c 'echo "$(hostname): $(apptainer version)"'
```

The `.sif` image and model weights must be at the same path on all compute nodes.

<a id="prepare-sif-image"></a>

## Preparing the SIF Image

Motor runs as an Apptainer instance and directly uses the local `.sif` image file on the compute node at startup, without pulling from an image repository. First generate a `.sif` using the MindIE Motor inference image, and select one of the following methods based on the image source:

- The image is in local Docker:

```bash
apptainer build /shared/motor.sif docker-daemon://<image-name>:<tag>
```

- The image is in an image repository:

```bash
apptainer pull /shared/motor.sif docker://<registry>/<image-name>:<tag>
```

Place the generated `.sif` file at a path accessible to all compute nodes, and fill in that absolute path in `motor_deploy_config.image_name` of `user_config.json`. In Slurm deployment, this field is the `.sif` file path, not the Docker image name.

## Starting the Service

After confirming that `apptainer version` is the same on all nodes and that the `.sif` image and model weight paths are consistent, start Motor according to [Service Deployment](./service_deployment.md).
