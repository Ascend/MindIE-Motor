# Agent Hint Verification Records

> Related design: [Agent Hint inference-side support](agent_hint.md)

## 1. Verification Goals and Scope

| Goal | Design mapping | Criteria |
| --- | --- | --- |
| spec/legacy protocol parsing and channel boundaries | §2, §4.1 | All fields placed; unknown fields go to raw_extra (including nested dotted paths); malformed WARN drop; body normalized block priority / legacy flat fallback |
| Session affinity role isolation/epoch/parent | §4.2 | P/U/D namespaces mutually invisible; epoch mismatch invalidation; parent propagation; LRU boundaries; env switches |
| Fresh balanced placement | §4.3 | Triple keys each effective; burst deterministic spreading; empty eligible fallback; shared table counting |
| Soft priority admission | §4.4 | Reservation consumption semantics (ordinary/high-priority/boundary); hot-update recompute; body extraction and request body replay; gate filtering and fallback |
| strict_priority trust mechanism | §4.5 | Trusted/stripped/forged paths; configuration validation; bypass and exemption behavior |
| Lifecycle state channel (in-band `session.state`) | §4.6 | State normalization (start/append/compact->running, stop->finalize); same-request manage edits; finalize cross-process pin release; public state endpoint absent |
| cache_control declaration lifecycle | §4.7 | Explicit TTL accounting; expiry release; keep-alive recency; finalize coordination without double release; TTL clamping; capacity eviction without action; ttl_explicit not serialized |
| **Acceptance boundary (affinity TTL)** | §4.7 | **This phase's acceptance criterion is affinity TTL (declaration ledger + pin keep-alive/expiry/release label), excluding real engine KV residency/eviction effects**; block-level retain/offload/prefetch is a later capability (requiring engine capability negotiation and completion feedback), at which point cache pressure, TTL in/out reuse, parent-child shared prefixes, and finalize on-device cases will be added, observing cached tokens, duplicate prefill, real residency, and P99 TTFT (verified separately for multi-worker / DP / P-D topologies) |
| Compatibility | §5, §6 | Zero baseline behavior change with everything off by default; existing configuration/clients unaffected |

## 2. Test Assets

| Test file | Coverage |
| --- | --- |
| `tests/coordinator/domain/test_agent_hint.py` | Spec schema, cache_control (ephemeral/ttl_s/range unit convergence, pin removed), ttl_explicit, malformed input |
| `tests/coordinator/domain/test_agent_hint_wire.py` | Body priority/strict extraction, cache_control engine translation, strict token trust gate |
| `tests/coordinator/domain/test_agent_session_status.py` | State machine transition contract, TTL, LRU |
| `tests/coordinator/domain/test_block_offset_translator.py` | Block coordinate conversion and None guard |
| `tests/coordinator/domain/test_cache_declaration.py` | Declaration table semantics: accounting/clamping/lazy-expiry queueing/sweep/renew/finalize/capacity eviction/env construction |
| `tests/coordinator/middleware/test_rate_limiter.py` | Reserved quota, strict bypass, hot update, body priority extraction and replay |
| `tests/coordinator/scheduler/runtime/__init__.py` + `test_session_affinity.py` | Role/epoch/parent/LRU/env |
| `tests/coordinator/scheduler/runtime/test_session_affinity_shared.py` | Shared table semantics, drop_all_roles, count_pins_by_instance |
| `tests/coordinator/scheduler/runtime/test_agent_status_channel.py` | notify/PUB branches, finalize drop linkage |
| `tests/coordinator/scheduler/runtime/test_cache_lifecycle.py` | Keeper integration: gating, never-raise, sweep->drop, touch, task start/stop |
| `tests/coordinator/scheduler/test_scheduler_client.py` | Pin resolution integration, gate filtering, balanced placement |
| `tests/coordinator/scheduler/test_cache_lifecycle_e2e.py` | Declaration->keep-alive->expiry release->finalize full chain |
| `tests/coordinator/scheduler/runtime/test_agent_hint_lifecycle.py` | In-band state-driven lifecycle, manage edit duplicate action suppression, local residency ledger, central forwarding flags |
| `tests/coordinator/api_server/test_agent_hint_inference_lifecycle.py` | Public `/agent-status` route absent, in-band stop releasing pin, state machine driving, central state normalization |
| `tests/coordinator/core/test_config.py` | New configuration section validation and default values |
| `tests/coordinator/core/test_config.py` (existing) | Ascend-side decode_first_token_timeout and other existing cases maintained |
| `tests/e2e/test_standalone_coordinator_smoke.py` | Standalone coordinator smoke |

## 3. Execution Environment

- Containerized environment: openEuler 24.03 + Python 3.11 (consistent with the gate compile/UT image), `TORCH_DEVICE_BACKEND_AUTOLOAD=0` (development machines without NPU passthrough skip torch_npu backend loading), `bash tests/run_tests.sh` (pytest wrapper, -n 6 parallel).

## 4. Execution Records

> 4.1-4.8 are historical execution records, all predating the body-only refactor; the header-version end-to-end results among them cannot serve as proof that the current protocol has passed. The focused regression records after the body-only refactor are in 4.9, and the Linux runner verification after the PR review fixes is in 4.10.

### 4.1 Unit and Integration Tests

| Scope | Command | Result |
| --- | --- | --- |
| Coordinator modules | `bash tests/run_tests.sh tests/coordinator/` | **2233 passed / 0 failed** / 37 skipped |
| Full-repo regression (pre-merge baseline) | `bash tests/run_tests.sh` | 4316 passed / 0 failed / 42 skipped |
| Full-repo regression (final after merging upstream `49e0595f`) | `bash tests/run_tests.sh` | **4387 passed / 0 failed** / 46 skipped |

(Execution time 2026-10-19; warnings are pre-existing and unrelated to this change. The final branch merged upstream `49e0595f` (flash engine KV offload events + DP statistics fix) added during the merge window, with conflict resolution: the `scheduler_client.py` scheduled log line uses the upstream's new labels + this side's `prio/aff/reason/sp` field union; `scheduler_connection_manager.py` uses the upstream `log_dp_stats` new semantics + this side's priority gate parameters.)

### 4.2 Static Checks

For all 32 Python files of this change, per the repository's pinned versions:

| Check | Version/config | Result |
| --- | --- | --- |
| ruff check | 0.14.14 + `pre-commit/pyproject.toml` | **0 error** |
| ruff format --check | Same | All formatted |
| pylint | v4.0.5 + `pre-commit/pyproject.toml` | **exit 0** (0 findings) |
| bandit | 1.9.4 + `pre-commit/pyproject.toml` | **exit 0** (B105 x 2 header name constants, B108 `/dev/shm` exempted with `# nosec` + reason) |
| check_modern_typing `--check` | Repository hook | Passed |
| check_header | Repository hook | Passed (2 files removed redundant `# -*- coding -*-` lines, Mulan header on the first line) |

The gitleaks offline binary was unavailable in the development environment and was not run this time (gate CI covers it).

### 4.3 End-to-End Verification (Lightweight: Real Coordinator Process + Mock Engine)

In an openEuler 24.03 container, a **real Coordinator process** was started from the source tree (`python -m motor.coordinator.main`, including InferenceWorker subprocesses and the workload-shm native library), with an OpenAI-compatible mock engine on the other end; all switches on: `MOTOR_SESSION_AFFINITY=1` (SHARED shared table + `PLACEMENT=balanced`), `MOTOR_CACHE_CONTROL_LIFECYCLE=1` (sweep 1s), `agent_status_config.enabled=true`, `strict_priority_config` enabled. The driver script drives both mgmt/infer planes over HTTP, with **24/24 checks all passing**:

| Scenario | Criteria (measured logs/responses) |
| --- | --- |
| Startup and topology | readiness false -> SET P-only -> readiness true |
| Session lifecycle | At the time, the state machine was verified by out-of-band state reporting; after the public channel removal, the lifecycle is driven by the in-band `session.state` (covered by unit tests) |
| Session affinity fresh->hit | Two same-session requests: `aff=fresh` -> `aff=hit` |
| Balanced placement | affinity INFO line `placement=balanced` |
| Parent session propagation | `session affinity parent session_id=s-2 parent_session_id=s-1` + `aff=parent` |
| finalize releasing pin | After finalize applied (tool->finalize), same-session request `aff=fresh` |
| Priority observability and trust gate | scheduled line `prio=3 aff=fresh reason=e2e-priority sp=3` (carrying `X-Strict-Priority-Token` + hint `strict_priority`) |
| Declaration lifecycle | Explicit `ttl_s=60` declaration accounted; about 60s later keeper log `retention elapsed; released session pin: session_id=s-ttl ... dropped=1`; subsequent request `aff=fresh` |
| Protocol boundary | Protocol fields read only from the request body `agent_hint`; `X-Agent-Hint` no longer serves as a protocol channel |

Known non-defect: the Coordinator ObsServer logs Prometheus parse
ERROR on the mock engine's `/metrics` output (the mock does not implement the metrics endpoint; real vLLM engines are unaffected).

### 4.4 End-to-End Verification (Full: Docker-Deployed Real vLLM Engine + Real Inference Traffic)

On a local machine (MindCluster single node, Atlas 800I A2 8x910B4, driver 26.1.1), a dual-container topology was started with `docker_deploy.py`,
and real inference traffic was sent to a **real vLLM engine (vllm-ascend 0.23.0rc1 / Llama3-8B-Chinese-Chat,
device 1)**, with the agent-hint full chain passing **23/23 checks**:

| Item | Content |
| --- | --- |
| Topology | `motor-mgmt` (Coordinator + Controller, 3 InferenceWorkers) + `motor-union-u0` (NodeManager + vLLM engine, union role) |
| Image | `mindie-motor-vllm:master` (built from this branch's source, CANN 9.0.1 base) |
| Real inference | `/v1/chat/completions` returns real model generation (Chinese self-description reply), `scheduled role=union` scheduling logs normal |
| agent-status | The legacy out-of-band channel was removed in the normalization refactor; the lifecycle is driven by the in-band `session.state` and verified by unit tests |
| Session affinity | `aff=fresh -> hit -> parent -> fresh after finalize` (scheduling log excerpts) |
| Balanced placement | `placement=balanced` (affinity INFO line) |
| Priority | `prio=3 ... reason=e2e-priority sp=3` (X-Strict-Priority-Token trust gate hit) |
| Declaration lifecycle | Explicit `ttl_s=60` accounted -> keeper `retention elapsed; released session pin ... dropped=1` -> subsequent request `aff=fresh` |
| Protocol boundary | Protocol fields read only from the request body `agent_hint`; `X-Agent-Hint` no longer carries the normalized protocol |

Difference from the lightweight e2e: the engine is a real vLLM multiprocess (APIServer + EngineCore + NPU worker),
with requests completing real prefill+decode through the instance endpoint registered by the NodeManager.

**Re-verification after review fixes**: after building all §4.5 fixes (tombstone/MSAFF5 layout/declaration promise slot write/keeper conditional release and rate limiting/trust gate hot update/redaction/state machine fan-out) into the image and redeploying, the same 23-item driver **23/23 passed**; the cross-worker GET view differences before the public channel removal went away with that channel.

### 4.5 Review Fixes (tobking, 2026-10-19)

Disposition records for 12 review comments (fix if reasonable; boundary-class items responded with explicit documentation):

| Review | Disposition |
| --- | --- |
| 194526225 / 194526268 (acceptance boundary: affinity TTL is not KV retention closed loop) | Adopted. §4.7 renamed affinity TTL with the boundary explicitly declared (the design §1 criteria table synchronized); real KV retention is a later capability, and the acceptance expansion plan is in §1's boundary row |
| 194526933 (prediction nested tool construction 500) | **Fixed**: `PredictionTool` construction brought within the exception boundary (WARN + drop entry); regression `test_malformed_prediction_tool_entry_never_raises` |
| 194527501 (1e999->inf->OverflowError breaking tolerance) | **Fixed**: all numeric entries uniformly use `_finite_int` (non-finite rejected + OverflowError caught), covering priority/strict/cache_control range/prediction/agent_status/session/context_edit; regression `test_non_finite_numbers_never_raise` (10 entry parameterized) |
| 194527742 (zero-out deletion truncating the probe chain) | **Fixed**: deletion changed to tombstone (probe chain intact, insertion prefers reusing tombstones); regression `test_drop_keeps_probe_chain_reachable_for_colliding_sessions` |
| 194527795 (session id truncated and unfindable/uncleanable) | **Fixed**: the slot session area now stores a sha256 digest label, consistent for any length/multi-byte id; regression `test_long_and_multibyte_session_ids_roundtrip` |
| 194527836 (full-table scan blocking the event loop) | **Fixed**: the shared table adds a per-(role, instance) incremental count area (reconciled at attach), `count_pins_by_instance` O(1); the keeper release is rate-limited per `_SWEEP_RELEASE_BATCH=64`; regressions `test_count_pins_by_instance_tracks_rebind_and_renewal`, `test_sweep_release_is_batch_bounded` |
| 194528015 (finalize terminal state holding only for a single worker) | **Fixed**: the PUB fan-out drives each worker's local state machine through `agent_status_state_listener` (terminal state irreversible cross-worker; a listener failure does not affect pin release); the old GET view limitation went with the public channel removal; regressions `test_pub_events_drive_local_state_machine`, `test_pub_state_listener_failure_never_breaks_pin_release` |
| 194528088 (out-of-band write authentication and ownership boundary) | **Fixed**: with the public `/agent-status` channel removed, that authentication boundary no longer exists; the in-band state goes through the existing API-key and rate-limit gates with the inference request |
| 194528148 (strict trust snapshot stale after hot update) | **Fixed**: the middleware live-reads the holder and `_apply_config_changes` refreshes synchronously; regression `test_strict_trust_config_hot_reload_takes_effect_immediately` (disable/rotate immediately effective) |
| 194528212 (strict token in DEBUG logs) | **Fixed**: `filter_sensitive_headers` list adds `x-strict-priority-token`; regression `test_filter_sensitive_headers_covers_strict_token` |
| 194528478 (old TTL mistakenly deleting another worker's renewed shared pin) | **Fixed**: declarations are recorded after the pin is established, and the retention promise expiry time (wall) is written into the shared slot (max-merge, MSAFF5 layout); before the keeper's expiry release, it compares the in-slot promise with the local declaration's expiry — if the in-slot promise is later, it hands over to the renewing worker's keeper (no infinite defer, LRU/stale fallback retained); regressions `test_renewal_stamp_only_advances_on_record`, `test_expired_declaration_defers_release_when_pin_renewed_elsewhere` |

### 4.6 Quality Fixes Before Merge (Same-Round Static Gate)

- `tests/coordinator/scheduler/test_cache_lifecycle_e2e.py`: F811 (parameter shadowing an imported fixture) changed to `@pytest.mark.usefixtures("native_lib")`; D209 docstring ending;
- `tests/coordinator/domain/test_agent_hint_wire.py`: W0404 (repeated import of base64 within a function);
- `tests/coordinator/scheduler/runtime/test_session_affinity_shared.py`: W0404 (repeated import within a subprocess target function; the module-level import already covers both fork/spawn launch methods);
- `session_affinity.py` <-> `session_affinity_shared.py` module-level circular reference (R0401): `SessionPin` and `_DEFAULT_MAX_ENTRIES` moved down to `session_affinity_shared.py` (the shared table and in-process table share the same type, and that module depends only on stdlib); `session_affinity.py` references and re-exports one-way, uniquifying the dependency direction; behavior and the external API path unchanged;
- `fastapi_middleware.py`: R1714 merging equal-value comparisons into `in`;
- `scheduler_client.py`: W0706 removed the redundant `except asyncio.CancelledError: raise` (3.8+ CancelledError is a BaseException, and `except Exception` does not catch it).

### 4.7 Review Fixes (PR #1196 Review Comments Supplement)

| Review | Disposition |
| --- | --- |
| The shared table's `record_balanced` only decremented the old instance count when rebinding to another instance, without incrementing the new instance count, so the shared pin count drift amplified the balanced skew | **Fixed**: the rebind branch now does `-1` on the old instance then `+1` on the new (consistent with `record`); regression `test_record_balanced_replacing_moves_counter_to_chosen` |
| `SimpleRateLimiter.update_config` only recomputed the `max_requests`/`window_size`-derived reserve, `priority_reserve_ratio` hot updates did not take effect, and `inference_server` did not pass that value either | **Fixed**: `update_config` adds `priority_reserve_ratio` (validated [0,0.9], invalid keeps the original), passed by `_apply_config_changes`; regressions `test_update_config_applies_priority_reserve_ratio`, `test_update_config_rejects_invalid_priority_reserve_ratio`, `test_inference_server_hot_reload_forwards_priority_reserve_ratio` |
| Public `/agent-status` endpoint removal | The public route, authentication switch, and related tests deleted with the normalization refactor; the lifecycle is carried only by the in-band `session.state` |
| The `count_pins_by_instance` comment promised an id >= `_COUNTER_INSTANCES` fallback to full-table scan, but it actually only checked role — out-of-range ids were uncounted in both directions | **Fixed**: each role's count area adds an overflow flag; when a pin with an out-of-range id exists, `count_pins_by_instance`/`record_balanced` counting falls back to the full-table scan (slot layout upgraded to MSAFF7); regression `test_count_pins_by_instance_out_of_range_id_falls_back_to_scan` |
| `record_balanced` with a `None` `session_id` (when only parent is carried and the parent pin does not exist, `resolve_session_pin` returns fresh) made the shared table's `_slot_session(None)` raise `AttributeError`, while the in-process table picked an instance but did not pin it | **Fixed**: both tables' `record_balanced` returns `None` early for non-string/empty session_ids, falling back to the regular policy; regression `test_record_balanced_without_session_id_returns_none` (both tables) |
| `AgentSessionStateMachine._expire_locked` fully iterated all session records on every access, making the state update/query path O(n) | **Fixed**: added an incremental expiry index `_expiry_order` ordered by `updated_at_ms` (maintained incrementally at apply), with expiry advancing only from the oldest end and stopping at the first live record (O(expired)); regressions `test_expiry_is_incremental_and_does_not_scan_live_table`, `test_expiry_index_tracks_updates_and_lru_evictions` |
| `strict_priority` token used ordinary `token in set(tokens)` comparison, with a timing side channel (prefix/match position detectable) | **Fixed**: `_constant_time_token_match` uses `hmac.compare_digest` constant-time comparison and iterates all candidate tokens without short-circuiting; regressions `test_strict_priority_token_uses_constant_time_compare` (asserting candidate count equals comparison count), `test_strict_priority_token_prefix_shared_values_match_exactly` |
| The default (non-balanced) affinity path did not apply the `required_engine_type`/`required_dispatch_capability` filters when constructing `eligible`, so an old pin hit after an engine type switch was 503 without cleanup | **Fixed**: extracted `_affinity_eligible_instance_ids` (engine/dispatch filtering + circuit-break exclusion), shared by the default and balanced paths; an incompatible pin resolves as `stale` and falls back to the regular policy; regression `TestAffinityEligibleInstanceIds` (engine/dispatch/breaker/no-filter four cases) |
| `record_balanced` unpack misalignment: `slot_retention` actually took the 10th item `pinned_endpoint`, so a same-key rebind would set `retention_expires` to an endpoint id, erasing the `cache_control` promise | **Fixed**: uniformly unpack in `_read_slot` order and extracted `_prepare_slot_overwrite_locked`; only a same-key rebind inherits retention; regressions `test_record_balanced_rebind_keeps_retention_not_endpoint`, `test_record_balanced_fresh_pin_has_zero_retention` |
| `replacing` only looked at the new key (always true), so evicting a live entry on a full table decremented the old instance count by the new request's role and wrote the evicted session's retention into the new session as-is | **Fixed**: distinguished by occupant "same-key rebind / empty slot-tombstone / live entry eviction" — eviction decrements by the occupant's own role/instance and zeroes retention; regressions `test_eviction_decrements_evicted_occupant_counter_across_roles`, `test_eviction_does_not_inherit_retention` |
| The eviction candidate was selected only by `last_used`, so `cache_control` pins within the declaration period could still be LRU-evicted | **Fixed**: `_find_slot` eviction prefers to skip slots with `retention_expires > now`, falling back to the oldest entry when all are protected; regressions `test_eviction_skips_retention_protected_pins`, `test_eviction_falls_back_when_all_pins_protected` |

### 4.8 Normalized Protocol Refactor Verification (2026-12-21, Header-Version Historical Record)

The numbers in this section record the header-version verification before the body-unification refactor, kept as historical evidence; the body-only focused regression results are in 4.9, and the Linux runner verification after the PR review fixes is in 4.10.

This refactor used the latest `master` as its baseline, verifying header-priority with body compatible fallback, field default grounding,
nested extension field preservation, `session.state` in-band lifecycle driving, and central-mode flag forwarding.
The public `/agent-status` route and `require_infer_auth` configuration were deleted, with the lifecycle driven by the in-request
`session.state` (carried by the request body's `agent_hint.session.state` after the body refactor).

| Scope | Command | Result |
| --- | --- | --- |
| AgentHint/lifecycle-related tests (11 files) | `bash tests/run_tests.sh --serial <11 files>` | **429 passed / 13 skipped** |
| Of which the core four groups (domain/wire/lifecycle/inference-lifecycle) | Same | **209 passed** |
| Full-repo regression (serial) | `bash tests/run_tests.sh --serial` | **8054 passed / 0 failed / 88 skipped** |

Related test sets: the core four groups + `test_agent_session_status.py`, `test_cache_declaration.py`,
`test_rate_limiter.py`, `test_agent_status_channel.py`, `test_scheduler_client.py`,
`test_session_affinity.py`, `test_cache_lifecycle_e2e.py`.

Key regression cases:

- `test_inference_server_does_not_expose_public_agent_status_route`: the public state route is removed;
- `test_parse_agent_hint_preserves_nested_extension_fields`: unknown fields within known blocks kept by dotted path;
- `test_apply_session_control_autofill_body_session_state_fallback`: body nested `session.state` fallback;
- `test_body_spec_session_block_populates_hint`: body normalized `session{}` block parsing (covering the old header override order);
- `test_inband_stop_releases_pins_without_state_machine`: pin release works in affinity-only mode too;
- `test_inband_central_forward_normalizes_state_and_flags`: central forwarding state normalization, action suppression flags, and the in-band edit list.

### 4.9 Body-Only Refactor Verification (2026-12-25, Local Regression Execution)

After the working tree unified the normalized protocol to the request body `agent_hint`, the focused suite was run under Windows Python 3.12.10 / pytest 9.2.0:

```text
python -m pytest tests\coordinator\domain\test_agent_hint.py tests\coordinator\domain\test_agent_hint_wire.py tests\coordinator\middleware\test_rate_limiter.py tests\coordinator\router\test_dispatch_request_id.py tests\coordinator\scheduler\test_cache_lifecycle_e2e.py tests\coordinator\test_http_server.py -q
376 passed, 4 skipped, 1 warning in 5.16s
```

Coverage points: `X-Agent-Hint` header ignored, body normalized block and legacy flat field priority, `x-session-id` fallback, middleware body priority extraction and replay, body strict declaration under token trust, dispatch nested session passthrough and private cache translation.

Environment note: the above Windows local focused results are kept only as a regression process record, not as the repository runner's acceptance conclusion; the Linux re-verification results using the repository runner are in 4.10.

Static checks: all changed Python files passed `python3 -m ruff check --config pre-commit/pyproject.toml <files>` and `python3 -m ruff format --check --config pre-commit/pyproject.toml <files>` (ruff 0.14.14, consistent with `.pre-commit-config.yaml`).

### 4.10 PR Review Fix Regression (2026-12-26, Linux/WSL2)

Environment: Linux/WSL2, Python 3.14.4, pytest 9.2.0; all tests run through the repository's sole entry `bash tests/run_tests.sh --serial`.

| Scope | Result |
| --- | --- |
| PR-related suite (including `tests/coordinator/middleware/test_middleware_equivalence.py`, 10 files total) | **696 passed / 2 warnings** |
| Full-repo serial regression | **8103 passed / 25 failed / 103 skipped / 2 xfailed**, 126 warnings, 247.67s |

The PR-related suite covers this modification and new cases: body parsing and priority, middleware body reading and replay, API empty-message validation, in-band lifecycle and central state forwarding, streaming response post-commit callbacks, configuration deprecation warnings, session terminal state and lifecycle actions; `test_middleware_equivalence.py` is included in the 696 passed.

The full-repo 25 failures are all in test paths not modified this time: 19 due to the test environment missing `transformers` / `confluent-kafka`, 3 due to the environment lacking the `python` command, and another 3 from Python 3.14 exception message assertions, async mock timing, and old module import path issues. The full-repo runner is not yet fully green, but this PR's related suite has passed; the above environment and baseline failures are not proof of this PR's passing, nor are they counted as regressions introduced by this change.

## 5. Compatibility Checks

- Under the default configuration (without setting any new switches/env), the baseline scheduling behavior is unchanged: all new logic is gated by `MOTOR_SESSION_AFFINITY*` / `MOTOR_CACHE_CONTROL_*` / `agent_status_config.enabled` / `priority_reserve_ratio` / `priority_load_threshold` / `strict_priority_config.enabled`, off by default;
- Existing clients (sending only legacy body fields) are zero-impact: legacy body fields continue to be parsed; normalized fields are parsed uniformly within the request body `agent_hint`, no longer reading `X-Agent-Hint`;
- `user_config.json` is incrementally compatible: new fields all have defaults, and existing configuration files need no modification — verified by actually loading `examples/deployer/config_tool/output_config/user_config.json` and passing `validate_config()` (all new switches read as the default off values);
- The scheduling log's `aff=` outcome values are unchanged, with new fields only appended.

## 6. Outstanding Items and Boundaries

- Engine-side KV actions (offload/prefetch, pause/suspend hooks) and request-level priority engine passthrough: depend on engine consumption capability, currently degraded to state tracking (see design §4.6);
- The strict_priority trust gate is a bootstrap (static tokens); after a product decision, it will migrate to a key table/mTLS, with no consumption-point changes;
- Prometheus metrics (hits/misses/stale/declaration count) are a later cross-cutting item;
- End-to-end on-machine joint debugging (DSH/Pi/Hermes three-harness interop) was verified in the development repository; this merge uses unit/integration tests and default-off compatibility as the acceptance baseline.
