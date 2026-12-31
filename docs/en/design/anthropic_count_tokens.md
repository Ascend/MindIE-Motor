# Anthropic Count Tokens: Implementation and Acceptance in v3.2.0

`POST /v1/messages/count_tokens` only counts the input tokens. The Coordinator sends one counting request to one native vLLM business endpoint, where the served model's own tokenizer, chat template, and multimodal processor interpret the messages. The external interface still uses the Anthropic request and response formats.

## Fault and Interface Boundaries

On the `upstream/v3.2.0` baseline `dd3b616a`, even when P correctly returns `200 {"input_tokens":7}`, the Handoff routing still treats it as a Prefill response and returns 502 for the missing `kv_transfer_params`. With only P and mixed-deployment fallback disabled, the inference topology check returns 503 early. Union requests can still succeed but occupy one inference resource allocation. These phenomena can be reproduced on a single machine with a real Coordinator ASGI route, a simulated Scheduler, and engines.

## How a Request Executes

1. `InferenceServer` registers a dedicated route, reusing the entry API Key and the configured rate limiting and request-body-size middleware. It parses the UTF-8 JSON, requiring the object to contain a non-empty model name and a non-empty messages array; the engine validates the specific message blocks. The client may omit `max_tokens`.
2. If the Worker has token or image obfuscation enabled, it returns 501. The Render of this version has no Anthropic counting contract; forwarding plaintext directly would break the obfuscation boundary.
3. Each Worker's event loop holds one `CountTokensProxy`. After validation passes, it acquires a local in-flight slot and returns 429 immediately when full. Endpoint selection, HTTP forwarding, and response body reading all happen within the slot. Success, exceptions, task cancellation, and timeouts all release the slot in `finally`.
4. It discovers roles and same-model vLLM instances from the current SchedulerClient's instance view. Cache warm-up reuses the client's warm-up mechanism. It prefers matching P pools; when no matching P pool exists, it checks U. It returns 503 when the scheduler lacks the required instances or circuit-breaker view, or when the matched P pool has no available endpoints. D and E do not participate in selection. The registered model name comparison follows the standalone deployment's case rules, and the model name sent to the engine stays as-is.
5. It considers only ACTIVE instances that are neither circuit-broken nor paused for new requests, and NORMAL endpoints. `Instance.get_all_endpoints()` excludes headless endpoints and honors the multi-endpoint switch. The Worker round-robins over the candidate endpoints of this request, reading the current view each time, to avoid reusing addresses that went offline.
6. It reuses the asynchronous connection to the endpoint `ip:business_port` through `HTTPClientPool` and the existing Infer TLS configuration. It POSTs the original path with a fixed setup, sends the request body as raw bytes, and sets the JSON Content-Type. It allows forwarding `anthropic-version`, `anthropic-beta`, and `x-request-id`. It reuses `TracerManager` to parse and inject the W3C `traceparent` and `tracestate`. The entry's API Key, Authorization, and Cookie are not copied to the engine request.
7. The counting proxy requests an uncompressed response, with a successful response body cap of 64 KiB. Within the cap, it keeps the status code, Content-Type, and the complete response body, including optional fields other than `input_tokens`. It returns 502 when the response exceeds the cap or the engine returns an unexpected content encoding for the request. Each request is sent at most once; the whole call creates no `RequestInfo`, invokes no `select_and_allocate`, and produces no KV handover, Decode request, or workload release.

| Code location | Responsibility |
| --- | --- |
| `motor/coordinator/api_server/inference_server.py` | Distinguishes Messages from Count Tokens; authentication, validation, obfuscation checks, total timeout |
| `motor/coordinator/api_server/count_tokens.py` | Worker concurrency cap, instance filtering, round-robin, forwarding, response handling |
| `motor/coordinator/router/upstream_error.py` | Bounded response body reading and upstream error mapping |
| `motor/config/coordinator.py` | Configuration defaults, JSON loading, and validation |

## Configuration and Fault Behavior

Existing configuration files can use the defaults directly. To adjust, configure under `motor_coordinator_config` in `user_config.json`:

```json
{
  "count_tokens_config": {
    "timeout_seconds": 30.0,
    "max_inflight": 32
  }
}
```

`timeout_seconds` is the total limit from entering the counting handler and reading the request body to completing the proxy. On expiry, the connection pool finishes closing the response before returning 504. The connection phase is also limited by `exception_config.connect_timeout`. `max_inflight` is the forwarding cap per Worker; for example, 4 Workers with 32 slots each forward at most 128 counting requests simultaneously. The limit is independent of the inference load and the gateway's general rate limiting. These two defaults are initial release values and need adjustment per the target model's maximum prompt length, multimodal overhead, and Worker count.

| Condition | Client result |
| --- | --- |
| Invalid JSON, missing model or messages | 400 |
| Gateway authentication failure | follows the entry's 401 / 403 |
| Counting forwarding concurrency full | 429 |
| Token or image obfuscation enabled | 501 |
| Scheduler not connected, missing required views, or no suitable endpoint | 503 |
| Engine connection or transfer failure | 502; timeouts are 504 |
| Upstream successful response over 64 KiB or unexpected content encoding | 502 |
| Engine returns 4xx / 5xx | Keeps the engine status code. The complete error body is returned as-is, keeping Content-Type and Retry-After. Over `upstream_error_body_max_bytes`, a bounded JSON error is returned |
| Target image lacks the native counting interface | Keeps the engine error (for example, 404), to distinguish engine version issues from service topology issues |

Registration information provides the engine type, model name, and health status; it cannot prove the image implements the counting interface, nor that the replicas share the same templates and tokenizer files. The deployment is responsible for ensuring the same model pool uses consistent images, templates, and tokenizers. This version uses the local instance pool and the native interface, with no extra capability probing, cross-role retry, or remote tokenizer service. WARNING logs distinguish "model not registered" from "matched pool has no available endpoints", and record the endpoint and exception type of upstream transfer failures. DEBUG logs record the engine status code and request byte counts.

## Acceptance

Code regressions run through the repository entry:

```bash
bash tests/run_tests.sh --serial tests/coordinator/api_server/test_count_tokens.py
bash tests/run_tests.sh tests/coordinator/ tests/config/ tests/examples/deployer/test_update_config_whitelist.py
```

Routing cases send requests from the real ASGI entry. The three scenarios of P+D, P-only with mixed-deployment fallback disabled, and U-only all require exactly one native forwarding, a complete counting response, and zero inference load allocation. They also cover multi-P round-robin, circuit breaking, exceptions and headless endpoints, model mismatches, missing scheduler views, tracing context, response body caps, connection pool cleanup after timeouts, and slot release. The ordinary Messages and OpenAI routes keep using the existing cases.

Joint testing with the target image should use the same request bodies, the same served model, and the corresponding gateway/engine credentials. In a test environment allowing direct connections, send the following request to the Coordinator and the selected P respectively (use U in a Union environment), adding authentication headers and TLS certificates per the deployment configuration:

```bash
curl -sS -i -H 'Content-Type: application/json' \
  --data-binary @count-request.json "${BASE_URL}/v1/messages/count_tokens"
```

The minimal content of `count-request.json` is `{"model":"<*actual served model name*>","messages":[{"role":"user","content":"Hello"}]}`. First compare the top-level `input_tokens` of the two 200 responses, then repeat with system prompts, multi-turn, tools, and image requests supported by the image. In a test environment keeping only P with mixed-deployment fallback disabled, counting should still succeed. Check that D's access records have no such request, then verify the inference path through the ordinary `/v1/messages`. Before the release, use the real traffic distribution to determine the timeout, concurrency, and P-side CPU headroom.
