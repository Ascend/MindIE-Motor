# Pod Permissions (seccomp and clone3)

## 1. Default Configuration

In this repository's deployment templates, the container `securityContext.seccompProfile` uses **`Unconfined`** by default, i.e. seccomp syscall filtering is not enabled. This configuration avoids thread creation failures caused by seccomp interception (such as `RuntimeError: can't start new thread`) and suits most deployment scenarios.

## 2. Background: seccomp and clone3

### 2.1 seccomp Overview

seccomp (secure computing mode) is the Linux kernel's syscall filtering mechanism. In Kubernetes, `securityContext.seccompProfile.type` commonly takes:

| Type | Description |
|------|------|
| **Unconfined** | seccomp filtering not enabled |
| **RuntimeDefault** | The default profile of the container runtime (containerd/docker, etc.) |
| **Localhost** | A node-local custom seccomp JSON file |

### 2.2 clone3 Differences Across Architectures

The syscalls that thread creation depends on differ across architectures:

| Architecture | Common syscalls | Notes |
|------|--------------|------|
| x86_64 / AMD64 | `clone`, `clone3` | Newer glibc versions may prefer clone3 |
| AArch64 / ARM64 | `clone`, `clone3` | Ascend and other ARM environments may also use clone3 |
| Others (MIPS, PPC, S390, etc.) | `clone`, `clone3` | Depends on the glibc and kernel versions |

The default profile of **RuntimeDefault** **does not allow clone3** under some runtime/version combinations, making programs that use pthreads, such as Python, report `can't start new thread`. The issue relates to the kernel version, containerd/docker, runc/crun, and the glibc version, and may behave differently on different nodes.

## 3. Optional Configurations

### 3.1 Option 1: Unconfined (default)

The current template default; no extra operation needed, with the best compatibility.

### 3.2 Option 2: RuntimeDefault

If your cluster runs normally with `seccompProfile.type: RuntimeDefault`, use RuntimeDefault directly for the runtime's default security filtering:

```yaml
securityContext:
  seccompProfile:
    type: RuntimeDefault
```

Verify in a test environment first, and use it in production after confirming there are no issues such as `can't start new thread`.

### 3.3 Option 3: Localhost custom profile (higher security level)

To raise the security level while keeping clone3 usable, use the Localhost method with a custom seccomp profile.

**Steps:**

1. Place the profile JSON on each node: `/var/lib/kubelet/seccomp/profiles/mindie/mindie-motor-seccomp-blacklist.json` (via a DaemonSet or manual copying)
2. Configure it in the business Pod's `securityContext`:

```yaml
securityContext:
  seccompProfile:
    type: Localhost
    localhostProfile: profiles/mindie/mindie-motor-seccomp-blacklist.json
```

**Profile blacklist reference (for reference only; adjust to your needs):**

```json
{
  "defaultAction": "SCMP_ACT_ALLOW",
  "architectures": [
    "SCMP_ARCH_X86_64",
    "SCMP_ARCH_X86",
    "SCMP_ARCH_X32",
    "SCMP_ARCH_AARCH64",
    "SCMP_ARCH_ARM",
    "SCMP_ARCH_MIPS",
    "SCMP_ARCH_MIPS64",
    "SCMP_ARCH_MIPS64N32",
    "SCMP_ARCH_MIPSEL",
    "SCMP_ARCH_MIPSEL64",
    "SCMP_ARCH_MIPSEL64N32",
    "SCMP_ARCH_PPC64LE",
    "SCMP_ARCH_S390X",
    "SCMP_ARCH_RISCV64"
  ],
  "syscalls": [
    {
      "names": [
        "bpf",
        "kexec_file_load",
        "kexec_load",
        "open_by_handle_at",
        "perf_event_open",
        "personality",
        "pivot_root",
        "ptrace",
        "reboot",
        "setdomainname",
        "sethostname",
        "setns",
        "syslog",
        "unshare"
      ],
      "action": "SCMP_ACT_ERRNO",
      "errnoRet": 1
    },
    {
      "names": ["finit_module", "init_module", "delete_module"],
      "action": "SCMP_ACT_ERRNO",
      "errnoRet": 1
    },
    {
      "names": ["mount", "umount", "umount2"],
      "action": "SCMP_ACT_ERRNO",
      "errnoRet": 1
    },
    {
      "names": ["adjtimex", "clock_adjtime", "clock_settime", "settimeofday", "stime"],
      "action": "SCMP_ACT_ERRNO",
      "errnoRet": 1
    }
  ]
}
```

The profile uses the "allow by default + blacklist" approach, explicitly rejecting only some high-risk syscalls, while common syscalls such as clone3 are allowed by default.

## 4. Troubleshooting

If `RuntimeError: can't start new thread` occurs:

- Check `seccompProfile.type`; change it to `Unconfined` first to verify
- Check the node's `dmesg`/audit logs for seccomp rejection records
- Compare the kernel, containerd, and glibc versions of the abnormal and normal nodes
