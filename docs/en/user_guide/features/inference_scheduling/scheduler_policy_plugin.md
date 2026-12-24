# Quick Integration of a Custom Endpoint Selection Plugin

This document describes how to write, install, and enable a custom instance/Endpoint selection plugin. The example sorts candidate Endpoints by their current load from low to high; the Motor core continues to be responsible for candidate filtering, final allocation, and load release.

## Environment Preparation

- The Coordinator is deployed and can connect to available inference instances; the Motor version supports the selection plugin API v2.
- `user_config.json`, as well as `pip`, `setuptools>=61`, and `wheel`, are ready.
- Confirm the Python interpreter used by the Inference Worker. All `python` commands in this document use that interpreter, and the plugin must also be installed in the same environment.

The plugin only sorts the candidate pool of an already-determined role, and cannot switch the aggregation or PD disaggregation topology. An explicitly specified instance and a valid session affinity pin take precedence and do not call the plugin.

Round-robin, load balancing, KV cache affinity, and dynamic bucket scheduling are delivered with Motor as in-process plugins and are still selected through the original P/D scheduling type configuration. The following steps apply to independently packaged customer plugins.

## Usage Steps

1. Write the plugin.

   Create a minimal project:

    ```text
    my_motor_policy/
    ├── pyproject.toml
    └── src/
        └── my_motor_policy/
            └── __init__.py
    ```

   Implement the policy in `src/my_motor_policy/__init__.py`:

    ```python
    from motor.coordinator.scheduler.policy.api import (
        EndpointSelectionPolicy,
        RankedCandidate,
        SelectionInput,
    )


    class LeastLoadPolicy(EndpointSelectionPolicy):
        api_version = 2

        def rank(self, selection: SelectionInput) -> list[RankedCandidate]:
            weight = float(self.options.get("instance_weight", 0.05))
            ranked = [
                RankedCandidate(
                    id=candidate.id,
                    score=candidate.active_tokens + weight * candidate.instance_active_tokens,
                )
                for candidate in selection.candidates
                if candidate.id not in selection.excluded
            ]
            return sorted(ranked, key=lambda item: (item.score, item.id.instance_id, item.id.endpoint_id))
    ```

   In the example above, the smaller the score, the higher the priority, and ties are broken stably by ID.
    - `selection.candidates`: contains the candidate snapshot available for this role.
    - `active_tokens`: the Endpoint load.
    - `instance_active_tokens`: the instance load.
    - `options`: comes from the configuration described later.

   Interface requirements:

    - Inherit the abstract base class `EndpointSelectionPolicy`, declare `api_version = 2`, and implement a **synchronous** `rank()`. The base class defines the ranking interface, and the plugin decides which algorithm to use.
    - Return a non-empty `RankedCandidate` list ordered by priority, or return `None` to give up this selection and use the built-in policy. `score` is used for log observation; Motor takes the first item of the list, and on a CAS conflict, calls the plugin again with the refreshed snapshot.
    - The returned IDs must come from the current candidates, must not be duplicated, and must not belong to `selection.excluded`; the scores must be finite numeric values.
    - Do not modify Motor state, perform long-running blocking operations, or rely on plugin objects shared across Workers. Each Inference Worker that enables the plugin has an independent plugin process per role, and even when the same configuration item covers multiple roles, instances are not shared.

   For the available data such as request length, model, user, and session fields and their limitations, see the "Customer Plugin Interface" section of the [design document](../../../../zh/design/scheduler_policy_plugin.md). The user/session metadata in the example is not an authenticated tenant identity.

2. Register and install the plugin.

   Register the Entry Point in `pyproject.toml` at the project root:

    ```toml
    [build-system]
    requires = ["setuptools>=61"]
    build-backend = "setuptools.build_meta"

    [project]
    name = "my-motor-policy"
    version = "0.1.0"
    requires-python = ">=3.10"

    [project.entry-points."mindie_motor.scheduling_policies"]
    "mycompany.least_load" = "my_motor_policy:LeastLoadPolicy"
    "mycompany.prefill_load" = "my_motor_policy:LeastLoadPolicy"
    "mycompany.decode_load" = "my_motor_policy:LeastLoadPolicy"

    [tool.setuptools.packages.find]
    where = ["src"]
    ```

   The `mycompany.least_load` on the left of the equals sign is the **plugin name** to be filled in the configuration; the right side is `Python module:class name`. Each plugin name must be unique in the same Python environment. Three entry names are registered here pointing to the same example class, so P/D can be configured separately by name; customers can also make two entries point to their own different implementations. Other plugin dependencies should be declared in the package metadata and prepared with the deployment environment.

   Enter the `my_motor_policy/` project directory, and build and install:

    ```bash
    python -m pip wheel --no-deps --no-build-isolation . -w dist
    python -m pip install dist/my_motor_policy-0.1.0-py3-none-any.whl
    ```

   After installation, you can first check whether the Entry Point can be discovered by that interpreter, and perform a local input/output verification of the policy:

    ```bash
    python - <<'PY'
    from importlib.metadata import entry_points
    from motor.coordinator.scheduler.policy.api import (
        CandidateId, CandidateSnapshot, RequestContext, SelectionInput,
    )

    matches = [ep for ep in entry_points(group="mindie_motor.scheduling_policies")
              if ep.name == "mycompany.least_load"]
    assert len(matches) == 1, f"expected one plugin entry, found {len(matches)}"
    policy = matches[0].load()(options={"instance_weight": 0.05})
    selection = SelectionInput(
        request=RequestContext("smoke-test", "prefill", "model", 10, 20),
        candidates=(
            CandidateSnapshot(CandidateId(1, 0), 20.0, 20.0, "10.0.0.1", "vllm"),
            CandidateSnapshot(CandidateId(2, 0), 5.0, 5.0, "10.0.0.2", "vllm"),
        ),
        excluded=frozenset(),
        attempt=0,
    )
    ranked = policy.rank(selection)
    assert ranked and ranked[0].id == CandidateId(2, 0), ranked
    print("Entry Point loaded successfully; local example prefers instance=2, endpoint=0")
    PY
    ```

   This check only verifies package discovery and the policy output; whether it is loaded by a running Worker and the actual selection still require step 5.

3. Container deployment.

   For Docker/Kubernetes, put the wheel and its dependencies into **the image actually used by the Coordinator**, and install them into the Python environment that starts Motor. The following is an illustration when building the image; `<motor-python>` must be replaced with the interpreter path used by Motor in the base image:

    ```dockerfile
    FROM <existing motor runtime image>
    COPY dist/my_motor_policy-0.1.0-py3-none-any.whl /tmp/my_motor_policy.whl
    RUN <motor-python> -m pip install --no-deps /tmp/my_motor_policy.whl
    ```

   Confirm that you have permission to install packages into that Python environment during the build stage, and use the plugin-containing image for all Coordinator replicas that run Inference Workers. Do not install only on the local machine or in a single temporary container: the package may be lost after the container is replaced. Image updates and restarts follow the existing deployment method.

4. Configure and enable the plugin.

   Merge the following configuration into `motor_coordinator_config.scheduler_config` of the existing `user_config.json`, keeping the other configuration in the file:

    ```json
    {
      "motor_coordinator_config": {
        "scheduler_config": {
          "prefill_scheduler_type": "load_balance",
          "decode_scheduler_type": "load_balance",
          "policy_plugin": [
            {
              "role": ["prefill"],
              "name": "mycompany.prefill_load",
              "options": {"instance_weight": 0.05},
              "timeout_ms": 100,
              "startup_timeout_ms": 5000,
              "cooldown_seconds": 30
            },
            {
              "role": ["decode"],
              "name": "mycompany.decode_load",
              "options": {"instance_weight": 0.2},
              "timeout_ms": 50,
              "startup_timeout_ms": 5000,
              "cooldown_seconds": 10
            }
          ]
        }
      }
    }
    ```

    | Configuration | Purpose |
    |------|------|
    | `role` | A mandatory non-empty array; `prefill`, `decode`, `union`, and `encode` are allowed; a string is not accepted, and duplicates within an item or overlap with other items both report an error |
    | `name` | A mandatory non-empty string that must exactly match the Entry Point name |
    | `options` | Passed to the constructor of the plugin for each role in this item, defaulting to `{}` |
    | `timeout_ms` | The waiting budget for a single plugin ranking exchange, defaulting to 50 milliseconds; in this example, P uses 100 milliseconds |
    | `startup_timeout_ms` | The waiting budget for the plugin startup handshake, defaulting to 5000 milliseconds |
    | `cooldown_seconds` | The cooldown time before background recovery after the plugin of this role fails, defaulting to 30 seconds |

   In the example above, P/D use different entry names, parameters, and budgets. If the same plugin name and configuration are used, they can be merged:

    ```json
    {
      "policy_plugin": [
        {"role": ["prefill", "decode"], "name": "mycompany.least_load", "options": {"instance_weight": 0.05}}
      ]
    }
    ```

   Merging only reuses the configuration; P/D still have their own plugin instances, child processes, locks, cooldowns, and metrics. One side being busy or failing does not occupy the other side's plugin execution channel. You can also use two items with the same name and different options. Union does not inherit the Prefill plugin configuration: in the aggregation scenario, `"union"` must be added explicitly; the same applies to Encode.

   Keep the existing built-in policies: `prefill_scheduler_type` is the default and fallback policy for P/U/E, and `decode_scheduler_type` is the default and fallback policy for D. When a role is not configured, or the plugin is busy, faulty, or timed out, the built-in policy originally configured for that role is used. Deleting `policy_plugin` or setting it to `[]` disables all plugins and does not create child processes.

   After successful configuration, the customer plugin takes over candidate ranking for that role. When the customer plugin is used successfully, the built-in KV affinity query or dynamic bucket is not run, and `matched` and `hit_rate` in the log are `None`. These built-in policies are executed when the corresponding role falls back.
   In addition, Each Worker has at most four plugin child processes.

   The single-object `policy_plugin: {"name": ..., "roles": [...]}` of the old draft explicitly reports a migration error; it must be changed to an outer list, and the key `roles` must be changed to a `role` array; the old `["prefill", "union"]` can be kept in a new item.
   A missing role/name, an unknown key, a duplicated role, an empty role array, or an illegal budget is a configuration error and cannot be ignored by relying on runtime fallback. For the complete migration example, see the [design document](../../../../zh/design/scheduler_policy_plugin.md).

   After configuration, restart all related Inference Workers according to the existing deployment method. A restart is also required after modifying the plugin package or configuration; new plugins are not discovered automatically at runtime.

5. Verify the plugin.

   1. **Check the loading log**: view the log of each Inference Worker and confirm that `Scheduling plugin loaded` contains `name=mycompany.prefill_load role=prefill` and `name=mycompany.decode_load role=decode` respectively. The child process log also records the package name, version, and Entry Point source.
   2. **Check the selection result**: send a normal request that goes through an enabled role to the inference service. Look for `scheduled` in the Worker log that processes the request, confirm that `policy` shows the corresponding plugin name, and verify that the selected instance/endpoint is as expected.
   3. **Check the call metrics**: replace the following address with an accessible Worker metaserver address and port, and then run the command.

      ```bash
      WORKER_METASERVER_URL="http://127.0.0.1:12000"
      curl -fsS "$WORKER_METASERVER_URL/metrics" | grep -E '^motor_policy_(loads|calls|errors|timeouts|fallbacks)_total'
      ```

      The default port is `inference_workers_config.worker_metaserver_base_port + worker_index`, with a starting value of `12000`. The listening address preferentially uses `POD_IP`, otherwise the Coordinator's listening address is used; `127.0.0.1` is only an example and is not guaranteed to be accessible in the container network. Setting `worker_metaserver_base_port=0` closes this scraping port.

      An increase in `motor_policy_loads_total` indicates successful loading; an increase in `motor_policy_calls_total` indicates that the plugin participated in ranking. Use `errors`, `timeouts`, and `fallbacks` to check faults or fallbacks.

      Query `motor_policy_fallbacks_by_reason_total` to see the specific fallback reasons; for example, `busy` means that the same-role plugin of this Worker is executing another ranking.

      Metrics are counted per Worker and per role, and Obs does not aggregate them automatically. A single request may not land on the Worker being viewed, so all related Workers should be checked; the pin path and roles that are not enabled do not call the plugin.

## FAQ

| Symptom | Check and Handling |
|------|------------|
| "Entry not found" or "multiple entries matched" is reported | Run the Entry Point check from step 2 in the Python environment actually used by the Worker; check the plugin name and the installed package, and remove packages with duplicate registration. |
| Only built-in policies after startup | Check whether the configuration list contains the requested role, whether `name` is registered, whether all Workers have the package installed, and whether a restart was performed after the modification. An explicit pin and valid session affinity preferentially use the original path. |
| The log reports plugin failure or `fallbacks` grows | Look for `Scheduling plugin failed` or `Scheduling plugin fallback` by role/name; check the constructor arguments, exceptions, candidate IDs, duplicate IDs, empty results, and non-finite scores. |
| `timeouts` grows | Check whether `rank()` blocks, its execution time, and `timeout_ms`. The Worker also falls back when the plugin is busy or cooling down; the budget is not a hard deadline for end-to-end requests. |
| Metrics are inaccessible or `calls` is 0 | Check whether the metaserver of the corresponding Worker is enabled and whether the address and port are reachable; confirm that the request hits that Worker and an enabled role, and does not take the pin path. |

The plugin executes in a child process with the same privileges as the Worker; process isolation is used for fault recovery, not as a security sandbox. For the interface, lifecycle, and complete fallback semantics, see [Candidate Endpoint Selection Plugin Design](../../../../zh/design/scheduler_policy_plugin.md).
