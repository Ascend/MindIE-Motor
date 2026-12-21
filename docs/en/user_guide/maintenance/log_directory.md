# Log and Diagnostic File Directory

Motor places the runtime logs, diagnostic output, and cache of compute units in the same directory by default, making it easy to locate files by service and instance; valid explicit paths are kept with priority. Each component is still responsible for file writing, formatting, rotation, and cleanup. This document describes the default directory rules and how to locate files.

## 1. Where to Look

After starting with the default root `/root/ascend/log` and the matching log mounts, look on the **host where the component resides**:

```text
/root/ascend/log/<model name>/<service_id>/
```

| Level | Meaning |
| --- | --- |
| `/root/ascend/log` | The default value of `motor_common_env.MOTOR_LOG_ROOT_PATH` in `env.json`, representing the common root inside the container |
| `<model name>` | The model name resolved from the deployment configuration, usually `served_model_name`; when not configured, it may fall back to the model configuration or weight path |
| `<service_id>` | The service identity generated in the environment-generation stage as `<job_id>_<Beijing time YYYYMMDDhhmmss>` |
| `<compute unit relative path>` | Distinguishes a NodeManager and the local engine it manages, composed according to the deployment form; see Section 2 |

In the following, the service directory is denoted as **S**, and the compute unit directory as **U**:

```text
S = <MOTOR_LOG_ROOT_PATH>/<model name>/<service_id>
U = S/<compute unit relative path>
```

When using the standard K8s templates that have an existing `plog-path` hostPath log volume, the deployer adjusts the in-container mount point according to `motor_common_env.MOTOR_LOG_ROOT_PATH`, mapping it by default to the same-named directory on the host. `infer_service_set` and `multi_deployment` can specify the host location through each component's `logging_config.host_log_dir`, with explicit values taking precedence over the same-name mapping; `single_container` still uses the same-name mapping. If the deployment snapshot lacks this volume, it is not created automatically.

When Docker creates a new container or creates one with one click, mounts are configured according to the same common root; if an existing mount already overrides the log root, that mount is reused; otherwise, a mount to the same-named directory on the host is added. The `--start` of an existing container does not create or adjust mounts.

If a path specified separately by a component lies outside the log root, you must confirm the mount yourself; a log root set separately for a role does not participate in automatic mounting. In multi-node deployment, files are distributed on the nodes where the components reside, and same-named service directories do not represent shared storage across nodes.

## 2. Common Directory Structure

The deployment forms differ only in the compute unit directory U; the component subdirectories use the same structure:

| Deployment form | Default structure of U | Example |
| --- | --- | --- |
| K8s multi-container: ISS, `multi_deployment` | `S/<Pod name>/<container name>` | `S/pod-prefill/vllm/` |
| K8s `single_container` | `S/<Pod name>/<container name>/<role-index>` | `S/pod-all/mindie-server/prefill-0/` |
| Docker only multi-container | `S/<container name>` | `S/engine-p/` |
| Docker only single-container | `S/<container name>/<role-index>` | `S/all-in-one/prefill-0/` |

When compatibility with legacy entries is maintained, if `COMPUTE_UNIT_LOG_SUBPATH` is not provided, `U=S` is used directly; single-container still isolates local instances by `S/<role-index>`. After omitting this layer, no additional directory isolation between compute units is provided. If the model name or service identity is missing, the startup script keeps the existing log path; when NodeManager is started directly and `SERVICE_ENGINE_LOG_PATH` is not set, the engine's original log configuration is also kept.

The following shows the default derived paths. The existence of a directory does not mean the corresponding feature is enabled or that files already exist; vLLM and SGLang use the corresponding branch according to the selected engine.

```text
S/
├── motor-control/
│   ├── controller/<hostname group>/<log file>
│   └── coordinator/<hostname group>/<log file>
└── <compute unit relative path>/                       U
    ├── motor/<hostname group>/<log file>       NodeManager log
    ├── cann/
    │   ├── work/
    │   │   ├── log/                         CANN plog
    │   │   ├── atrace/                      CANN trace
    │   │   └── FE/<pid>/fusion_result.json   GE fusion information
    │   ├── cache/                           Ascend / GE native cache subdirectories
    │   └── torchinductor/                   Inductor / Autofuse compilation artifacts
    ├── triton/.triton/{cache,dump,override}/
    ├── vllm/
    │   ├── vllm_ascend/                      engine service log
    │   ├── xdg/cache/vllm/                   engine cache
    │   ├── xdg/config/vllm/                  engine configuration
    │   ├── runtime/config/runtime_config.json
    │   ├── runtime/report/                  precision monitoring report
    │   ├── runtime/kv_cache/                precision monitoring dump
    │   └── watchdog/                        hang diagnosis output
    └── sglang/profile/                      profiling output
```

### 2.1 File Purpose and Control Method

All compute-plane paths in the table are relative to U. Configuration files and cache are also part of the unified directory and cannot all be treated as ordinary logs during cleanup.

| Content | Directory or file | Path control method | Generation conditions and notes |
| --- | --- | --- | --- |
| Motor runtime log | `motor/`; the control plane uses `S/motor-control/<role>/` | `MOTOR_LOG_PATH` | Output according to the Motor log configuration; the Logger continues to append the hostname group |
| CANN plog | `cann/work/log/` | `ASCEND_WORK_PATH` | Motor does not set `ASCEND_PROCESS_LOG_PATH`; when the user already has this variable, it is handled according to the native CANN priority |
| CANN trace | `cann/work/atrace/` | `ASCEND_WORK_PATH` | Generated by the native CANN trace recording mechanism |
| GE compilation cache | `cann/cache/` | `ASCEND_CACHE_PATH` | Triggered by compilation; dedicated GE / ACL configurations still take effect at native priority |
| GE fusion information | `cann/work/FE/<pid>/fusion_result.json` | `ASCEND_WORK_PATH` | Controlled by native configurations such as `ge.exportCompileStat` |
| vLLM-Ascend service log | `vllm/vllm_ascend/` | `ascend_log_path` in the `additional_config` JSON | The default path is added when not configured, and valid explicit paths are kept; whether each engine process fully uses this path depends on the framework version |
| vLLM cache and configuration | `vllm/xdg/{cache,config}/vllm/` | `XDG_CACHE_HOME`, `XDG_CONFIG_HOME` | The engine appends `vllm` under the XDG base directory; dedicated `VLLM_*` paths still have native priority |
| Precision monitoring configuration, report, and dump | `vllm/runtime/` | `runtime_config_path`, `runtime_report_dir`, `runtime_dump_dir` | See below for version requirements; the configuration file content is not generated, and detection, dump, or hot update is not actively enabled |
| vLLM Watchdog | `vllm/watchdog/` | `watchdog_config.dump_dir` | See below for version requirements; a valid explicit non-empty path is kept, and a default or empty value remains disabled without auto-completing the path |
| SGLang profiler | `sglang/profile/` | `SGLANG_TORCH_PROFILER_DIR` | Triggered by the native profiling flow; the `output_dir` in the request can override it |
| Triton cache, dump, and configuration input | `triton/.triton/` | `TRITON_HOME` | The component appends `.triton`; dedicated `TRITON_*` paths still have native priority |
| Inductor / Autofuse | `cann/torchinductor/` | `TORCHINDUCTOR_CACHE_DIR` | Triggered by compilation; it may contain `autofused_*`, `.so`, `.bin`, and so on, and the final binaries may also follow the upper-level output path |

The common path environment variables follow "use the default path when not configured, and keep valid explicit values with priority": including `MOTOR_LOG_PATH`, `ASCEND_WORK_PATH`, `ASCEND_CACHE_PATH`, `TORCHINDUCTOR_CACHE_DIR`, `XDG_CACHE_HOME`, `XDG_CONFIG_HOME`, `TRITON_HOME`, and `SGLANG_TORCH_PROFILER_DIR`. A warning is output when an explicit path deviates from the default directory. Dedicated paths such as `VLLM_*` and `TRITON_*` still take effect at the component's original priority.

vLLM's `ascend_log_path` and the three runtime paths determined by version also keep valid explicit values and warn when they deviate from the default directory; only unconfigured paths are completed by Motor. The Watchdog's valid non-empty `dump_dir` follows the same keep-and-warn rule. The mounting, write permissions, and multi-instance isolation of explicit paths are ensured by the user; Motor does not automatically append instance directories or adjust mounts for them.

The three runtime paths require **`vllm-ascend >= 0.33.0`**, while Watchdog independently requires **`vllm >= 0.33.0`**. The full version is compared according to PEP 440; for example, `0.33.0rc1` and `0.33.0.dev1` are below the threshold, while `0.34.0rc1` and `0.34.0.dev1` meet it. When the version is below the threshold or cannot be read or parsed, Motor does not pass in the three runtime paths or the whole set of Watchdog parameters; the corresponding items explicitly configured by the user are also omitted, and a warning is output. Failure to compare does not mean the engine is confirmed unsupported.

Path configuration does not automatically enable the diagnostic features above, nor does it guarantee that running ordinary inference produces trace, fusion information, Autofuse, runtime, or Watchdog files. During the initialization stage there may only be empty directories; the runtime configuration file needs to be provided by the framework's existing mechanism.

## 3. Relationship with Container Log Collection

| Method | Data source | Save location |
| --- | --- | --- |
| Logs, diagnostic files, and cache written by components | Motor, the engine, and dependent components write files themselves | The default unified directory or an explicitly specified path; when a mount overrides it, saved to the corresponding directory on the host |
| `auto_log_collect` / `show_log.sh` | Tracks and collects the container output of the Pod | Under `examples/deployer/log_collect/log/` on the deployment side |

The two links are independent; the files written by components do not replace container output collection, nor are they all merged into one log. For the usage of container output collection, see [Log instructions in Quick Start](../quick_start.md).

Engine processes that do not consume the path configuration, output before path initialization, and other bypass components may still write to native default locations. For example, the API Server of some older vLLM-Ascend versions keeps the global `/root/ascend/log/vllm_ascend/` log; Motor does not move these files afterward. When locating problems, cross-check the native directories and container output by component and occurrence time.
