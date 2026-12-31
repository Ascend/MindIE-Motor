# PreStop Graceful Shutdown

When a K8s Engine Pod (P/D/union) is deleted, scaled in, or rolled out, the scripts in this directory are executed through `lifecycle.preStop` to **stop accepting new requests + wait for in-flight inference to complete + exit the container**.

## File Description

| File | Function |
|------|------|
| `prestop.sh` | K8s preStop entry: finds the NM PID, invokes `prestop.py`, and sends SIGTERM to exit the NM |
| `prestop.py` | Core logic: invokes the NM pause, polls the local engine metrics, and waits for draining |

During deployment, `deploy.py` packs both files into a ConfigMap (`k8s_utils.py`); the in-Pod path is `$CONFIGMAP_PATH/prestop.sh`.

## Workflow

```text
K8s preStop
  → prestop.sh
    → ps finds the NM PID (grep NodeManager)
    → prestop.py POST /node-manager/pause (endpoint → PAUSED; the control plane no longer schedules new requests)
    → polls this Pod's engine GET /metrics (waiting + running == 0 or a 15s timeout)
    → kill -TERM NM (signal_handler → stops the Daemon/Heartbeat → exits)
  → Pod exits
```

## Usage

### Automatic (recommended)

After `deploy.py` deployment, the Engine YAML is configured with:

```yaml
lifecycle:
  preStop:
    exec:
      command: ["bash", "-c", "$CONFIGMAP_PATH/prestop.sh"]
terminationGracePeriodSeconds: 30
```

### Manual debugging (inside the Engine Pod)

```bash
# Simulate preStop
bash $CONFIGMAP_PATH/prestop.sh

# Or run the Python script alone, with adjustable parameters
python3 $CONFIGMAP_PATH/prestop.py --max-wait 15 --poll-interval 3
```

## Parameters

`prestop.py` supports:

| Parameter | Default | Description |
|------|------|------|
| `--max-wait` | 15 | Maximum seconds to wait for draining |
| `--poll-interval` | 3 | Polling interval in seconds |

## Required Environment Variables

| Variable | Description |
|------|------|
| `POD_IP` | This Pod's IP, used to access the NodeManager |
| `CONFIGMAP_PATH` | ConfigMap mount path (for example, `/mnt/configmap`) |
| `CONFIG_PATH` | Runtime configuration path (for example, `/usr/local/Ascend/Motor/conf`) |

The NodeManager port is read from `user_config.json`, defaulting to **1026**.

## Related NodeManager Interfaces

| Interface | Description |
|------|------|
| `POST /node-manager/pause` | Invoked by PreStop; returns the `engine_metrics_targets` of non-headless native engines |
| `POST /node-manager/resume` | Restores on PreStop cancellation (for example, a roll-back during rollout) |

## Logs

The output is redirected to the stdout of PID 1 and can be viewed with `kubectl logs <pod>`. Keywords:

- `[prestop] Args:` / `[prestop] Exit code:`
- `Found NM PID`
- `active=` (the number of queued/running requests per round)
- `All requests drained` or `Timeout`
- `Sent SIGTERM to NM PID`

## Testing

```bash
bash tests/run_tests.sh tests/e2e/test_prestop_e2e.py
```

## Standalone MemCache Scale-In Data Migration

For the configuration and steps of proactive scale-in migration, see [KV pooled migration capability](../../../docs/zh/user_guide/features/inference_scheduling/kv_cache_store/kv_migration.md). When the feature is enabled, deployment also applies the read-only Role and RoleBinding in the Controller namespace, and you must ensure that qualified instances that will be retained exist in the same pool.

When the Pod terminates, `preStop` attempts migration after traffic draining. The submission may be skipped when conditions are not met, and the Pod still exits after the migration fails or times out. The migration budget is controlled by `kv_migration_timeout_sec`, 30 seconds by default, counted separately from the `--max-wait` used to wait for request draining.

When verifying results, query the job result with the `drain_id` from the `preStop` logs. If the submission result is unknown, keep the NodeManager's job records and check the MetaService logs before retrying, to avoid duplicate submissions.
