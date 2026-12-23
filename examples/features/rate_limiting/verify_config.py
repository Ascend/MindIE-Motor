# Copyright (c) Huawei Technologies Co., Ltd. 2025-2026. All rights reserved.
# MindIE is licensed under Mulan PSL v2.
# You can use this software according to the terms and conditions of the Mulan PSL v2.
# You may obtain a copy of Mulan PSL v2 at:
#         http://license.coscl.org.cn/MulanPSL2
# THIS SOFTWARE IS PROVIDED ON AN "AS IS" BASIS, WITHOUT WARRANTIES OF ANY KIND,
# EITHER EXPRESS OR IMPLIED, INCLUDING BUT NOT LIMITED TO NON-INFRINGEMENT,
# MERCHANTABILITY OR FIT FOR A PARTICULAR PURPOSE.
# See the Mulan PSL v2 for more details.

"""Verify rate limiting example configs without starting the coordinator.

Checks performed:
  1. simple provider: the user config JSON is loadable into RateLimitConfig,
     the effective token-bucket parameters are derived as documented
     (capacity == max_requests, refill_rate == max_requests / window_size),
     and the bucket actually rejects when the window budget is exhausted
     and refills over time.
  2. olc provider: olc_config_path is a directory (mirrors the validation in
     motor/config/coordinator.py) containing overload-config.properties whose
     olc.stub.jsonfile.name points at an existing rule JSON, the SDK domain
     matches the rule file's "domain", and the rules carry the
     group/flow structure expected by OlcFastAPIAdapter.

The olc checks are structural only: olc is an external package, so this script
cannot assert how several matching rules are arbitrated at runtime.

Usage:
  python verify_config.py                                  # verify this example's configs
  python verify_config.py --simple-json <path> --olc-dir <dir>
"""

import argparse
import json
import os
import sys
import time

HERE = os.path.dirname(os.path.abspath(__file__))
REPO_ROOT = os.path.dirname(os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__)))))
sys.path.insert(0, REPO_ROOT)

# Import failures must surface as a readable FAIL, not a traceback or a silent
# skip of the core parsing validation.
try:
    from motor.coordinator.middleware.rate_limiter import SimpleRateLimiter, TokenBucket
    from motor.config.coordinator import RateLimitConfig
except ImportError as _import_error:  # pragma: no cover - reported via FAIL below
    SimpleRateLimiter = TokenBucket = RateLimitConfig = None
    IMPORT_ERROR = _import_error
else:
    IMPORT_ERROR = None

DEFAULT_SIMPLE_JSON = os.path.join(HERE, "config", "simple_user_config.json")
DEFAULT_OLC_DIR = os.path.join(HERE, "config", "olc")

# OLC ships more modes than the two used by this example; accept the full set
# so custom configs are not rejected for using valid modes.
VALID_FLOW_MODES = ("quota", "concurrent", "qps", "response_quota")
VALID_TIME_UNITS = ("second", "minute", "hour", "day")
OLC_PROPERTIES_NAME = "overload-config.properties"


def positive_int(value):
    """Coerce a JSON value to a positive int, or return None if impossible.

    Rule fields are user-editable JSON, so a string (even a numeric one like
    ``"50"``) or null must produce a located FAIL at the offending rule
    instead of a ValueError that escapes to the generic handler and loses the
    rule context. Production loads these fields via a raw ``setattr``, so a
    numeric string would be stored as-is and break the later bound checks
    (``int <= str`` raises ``TypeError``) and the runtime rate-limit
    arithmetic — silently coercing it here would report a PASS the service
    cannot honor.

    ``bool`` is rejected explicitly (it is an ``int`` subclass in Python, so
    ``True`` would otherwise silently become 1), as are non-integral floats
    (``int(3.7)`` would silently truncate the configured quota).
    """
    if isinstance(value, (bool, str)):
        return None
    if isinstance(value, float) and not value.is_integer():
        return None
    try:
        number = int(value)
    except (TypeError, ValueError):
        return None
    return number if number > 0 else None


def check_simple(simple_json: str) -> bool:
    print(f"== simple provider: {simple_json}")
    if SimpleRateLimiter is None or RateLimitConfig is None:
        print(
            f"  FAIL: motor package import failed ({IMPORT_ERROR}); "
            "run from the repo root with the runtime dependencies installed"
        )
        return False
    if not os.path.isfile(simple_json):
        print("  FAIL: config JSON not found")
        return False
    try:
        with open(simple_json, encoding="utf-8") as f:
            config = json.load(f)
    except (OSError, json.JSONDecodeError) as e:
        print(f"  FAIL: cannot load config JSON ({type(e).__name__}: {e})")
        return False

    version = config.get("version")
    if version is not None and version != "v2.0":
        print(f"  FAIL: user_config 'version' must be 'v2.0', got {version!r}")
        return False

    coordinator = config.get("motor_coordinator_config", {})
    if not isinstance(coordinator, dict):
        print(f"  FAIL: motor_coordinator_config must be an object (got {type(coordinator).__name__})")
        return False
    section = coordinator.get("rate_limit_config")
    if not isinstance(section, dict):
        print("  FAIL: motor_coordinator_config.rate_limit_config must be an object")
        return False
    if section.get("provider", "simple") != "simple":
        print("  FAIL: provider must be 'simple' for this config")
        return False
    if not section.get("enable_rate_limit", False):
        print("  FAIL: enable_rate_limit must be true")
        return False
    if section.get("scope", "global") != "global":
        # current production middleware only implements the global scope
        print(f"  FAIL: scope must be 'global' (got {section.get('scope')!r}); other scopes are not supported yet")
        return False

    error_status_code = section.get("error_status_code", 429)
    # Same bound as CoordinatorConfig.validate_config() (motor/config/coordinator.py)
    # and the official user guide: 100-599. Restricting this to 4xx/5xx would
    # reject a config the service itself accepts (e.g. a 3xx redirect).
    if (
        isinstance(error_status_code, bool)
        or not isinstance(error_status_code, int)
        or not 100 <= error_status_code <= 599
    ):
        print(f"  FAIL: error_status_code must be an HTTP status code in [100, 599] (got {error_status_code!r})")
        return False
    priority_reserve_ratio = section.get("priority_reserve_ratio", 0.0)
    # Same bound as CoordinatorConfig.validate_config() (motor/config/coordinator.py):
    # values above 0.9 pass here but would be rejected at service startup, which
    # would make this preflight check a false green.
    if not isinstance(priority_reserve_ratio, (int, float)) or not 0.0 <= priority_reserve_ratio <= 0.9:
        print(
            f"  FAIL: priority_reserve_ratio must be in [0.0, 0.9] "
            f"(got {priority_reserve_ratio!r}); it reserves a fraction of bucket capacity"
        )
        return False

    # Introspect the config class so unknown keys (typo suspects) fail the
    # check instead of being silently dropped with defaults still applied.
    if hasattr(RateLimitConfig, "__dataclass_fields__"):
        config_fields = {f.name for f in RateLimitConfig.__dataclass_fields__.values()}
    elif hasattr(RateLimitConfig, "model_fields"):  # pydantic v2
        config_fields = set(RateLimitConfig.model_fields)
    else:  # cannot introspect; pass everything through to surface errors
        config_fields = set(section)
    unknown = sorted(set(section) - config_fields)
    if unknown:
        print(f"  FAIL: unknown keys in rate_limit_config (check for typos): {unknown}")
        return False

    try:
        parsed = RateLimitConfig(**section)
    except TypeError as e:
        print(f"  FAIL: RateLimitConfig construction failed ({e})")
        return False
    max_requests, window_size = parsed.max_requests, parsed.window_size
    skip_paths = parsed.skip_paths
    print(f"  RateLimitConfig parsed OK: max_requests={max_requests}, window_size={window_size}s")

    # Guard the division below: a zero/negative window_size would crash with a
    # traceback instead of a readable FAIL.
    if not max_requests or not window_size or max_requests <= 0 or window_size <= 0:
        print(
            f"  FAIL: max_requests/window_size must be positive "
            f"(got max_requests={max_requests!r}, window_size={window_size!r})"
        )
        return False

    # Effective token-bucket derivation, as documented in the README
    limiter = SimpleRateLimiter(
        max_requests=max_requests,
        window_size=window_size,
        priority_reserve_ratio=section.get("priority_reserve_ratio", 0.0),
    )
    if limiter.capacity != max_requests:
        print(f"  FAIL: capacity must equal max_requests (capacity={limiter.capacity}, max_requests={max_requests})")
        return False
    if abs(limiter.refill_rate - max_requests / window_size) >= 1e-9:
        print(
            f"  FAIL: refill_rate must equal max_requests / window_size "
            f"(refill_rate={limiter.refill_rate}, expected {max_requests / window_size})"
        )
        return False
    print(f"  token bucket: capacity={limiter.capacity}, refill_rate={limiter.refill_rate}/s")

    # Behavioral checks with a raw token bucket: exercising rejection paths
    # through SimpleRateLimiter.is_allowed() would additionally invoke the
    # alarm-reporting callback (ControllerApiClient, seconds-long timeout) on
    # the first rejected request, which this offline check must avoid.
    # Burst: capacity 5, refill negligible during the loop -> exactly 5 admitted.
    small = TokenBucket(capacity=5, refill_rate=5.0 / 60)
    allowed = sum(1 for _ in range(10) if small.try_consume(1))
    if allowed != 5:
        print(f"  FAIL: expected exactly 5 admissions in a fresh 5-token bucket, got {allowed}")
        return False
    print("  burst rejection OK (5 allowed, 5 rejected with 429 semantics)")

    # Refill: use the raw token bucket (capacity 5, refill 5/s) and wait one second.
    bucket = TokenBucket(capacity=5, refill_rate=5.0)
    if not bucket.try_consume(5):
        print("  FAIL: fresh bucket must admit full capacity")
        return False
    if bucket.try_consume(1):
        print("  FAIL: empty bucket must reject")
        return False
    time.sleep(1.2)
    if not bucket.try_consume(1):
        print("  FAIL: bucket did not refill after 1.2s at 5 tokens/s")
        return False
    print("  window refill OK (1 token available again after 1.2s at 5 tokens/s)")

    if not skip_paths:
        print("  WARN: skip_paths is empty; health/metrics probes may be throttled")
    print("  PASS")
    return True


def check_olc(olc_dir: str) -> bool:
    print(f"== olc provider: {olc_dir}")
    # Mirror the validation in motor/config/coordinator.py
    if not os.path.isdir(olc_dir):
        print("  FAIL: olc_config_path must be an existing directory")
        return False

    # OLC initialization reads overload-config.properties from this directory;
    # without it the middleware falls back to the simple provider and every
    # path rule below would silently never take effect.
    properties_path = os.path.join(olc_dir, OLC_PROPERTIES_NAME)
    if not os.path.isfile(properties_path):
        print(
            f"  FAIL: {OLC_PROPERTIES_NAME} not found in olc_config_dir "
            "(without it OLC init fails and falls back to the simple provider)"
        )
        return False
    properties = {}
    try:
        with open(properties_path, encoding="utf-8") as f:
            for line in f:
                line = line.strip()
                if line and not line.startswith("#") and "=" in line:
                    key, _, value = line.partition("=")
                    properties[key.strip()] = value.strip()
    except OSError as e:
        print(f"  FAIL: cannot load {OLC_PROPERTIES_NAME} ({type(e).__name__}: {e})")
        return False
    if properties.get("olc.sdk.switch") != "on":
        print(f"  FAIL: {OLC_PROPERTIES_NAME} must set olc.sdk.switch=on for OLC to engage")
        return False
    rule_file_name = properties.get("olc.stub.jsonfile.name")
    if not rule_file_name:
        print(
            f"  FAIL: {OLC_PROPERTIES_NAME} missing olc.stub.jsonfile.name "
            "(OLC loads exactly the rule file named there, not every .json in the directory)"
        )
        return False
    rule_file_path = os.path.join(olc_dir, rule_file_name)
    if not os.path.isfile(rule_file_path):
        print(f"  FAIL: rule file {rule_file_name!r} referenced by olc.stub.jsonfile.name not found")
        return False

    # Validate every .json rule file that OLC would load; unreferenced ones
    # only get a warning so a stray file does not invalidate the check.
    all_json = sorted(f for f in os.listdir(olc_dir) if f.endswith(".json"))
    unreferenced = [f for f in all_json if f != rule_file_name]
    if unreferenced:
        print(
            f"  WARN: .json files present but not referenced by olc.stub.jsonfile.name "
            f"(OLC will not load them): {unreferenced}"
        )

    rule_files = [rule_file_name]
    for name in rule_files:
        path = os.path.join(olc_dir, name)
        try:
            with open(path, encoding="utf-8") as f:
                doc = json.load(f)
        except (OSError, json.JSONDecodeError) as e:
            print(f"  FAIL: cannot load {name} ({type(e).__name__}: {e})")
            return False
        if "domain" not in doc:
            print(f"  FAIL: {name} missing 'domain'")
            return False
        # OLC associates the loaded rules with the SDK domain; a mismatch
        # means the rules file is parsed but never matched to traffic.
        if properties.get("olc.sdk.domain") != doc["domain"]:
            print(
                f"  FAIL: {name} domain {doc['domain']!r} does not match "
                f"olc.sdk.domain {properties.get('olc.sdk.domain')!r} in {OLC_PROPERTIES_NAME}"
            )
            return False
        rules = doc.get("rules")
        if not isinstance(rules, list) or not rules:
            print(f"  FAIL: {name} must contain a non-empty 'rules' list")
            return False
        # How several rules hitting the same URL are combined is decided inside
        # the external olc package, which is not vendored here, so this check
        # only rejects the case that is unambiguous from the config alone:
        # equal URLs under groups with different priorities, where the
        # lower-priority group cannot win.
        url_priorities = {}
        for i, rule in enumerate(rules):
            where = f"{name}#rules[{i}]"
            if not isinstance(rule, dict):
                print(f"  FAIL: {where} must be an object (got {type(rule).__name__})")
                return False
            group, flow = rule.get("group", {}), rule.get("flow", {})
            if not isinstance(group, dict) or not isinstance(flow, dict):
                print(f"  FAIL: {where} group and flow must be objects")
                return False
            if not group.get("name") or not flow.get("name"):
                print(f"  FAIL: {where} group.name / flow.name required")
                return False
            tags = group.get("tags", [])
            if not isinstance(tags, list) or any(not isinstance(t, dict) for t in tags):
                print(f"  FAIL: {where} group.tags must be a list of objects")
                return False
            if not any(t.get("values") for t in tags):
                print(f"  FAIL: {where} needs at least one tag with non-empty values (URL/Method/IP/...)")
                return False
            paths = [v for t in tags if t.get("tag") == "URL" for v in t.get("values", [])]
            priority = group.get("priority")
            for p in paths:
                known = url_priorities.setdefault(p, (priority, group["name"]))
                if known[0] != priority:
                    print(
                        f"  FAIL: {where} URL {p} is covered by groups with different priorities "
                        f"({known[1]}={known[0]} vs {group['name']}={priority}); "
                        "keep one priority per URL so no rule is shadowed"
                    )
                    return False
            mode = flow.get("flowControlMode")
            if mode not in VALID_FLOW_MODES:
                print(f"  FAIL: {where} flowControlMode must be one of {VALID_FLOW_MODES}")
                return False
            rate_limit = positive_int(flow.get("rateLimit"))
            if rate_limit is None:
                print(f"  FAIL: {where} rateLimit must be a positive integer (got {flow.get('rateLimit')!r})")
                return False
            time_interval = None
            if mode == "quota":
                if flow.get("timeUnit") not in VALID_TIME_UNITS:
                    print(f"  FAIL: {where} quota flow needs timeUnit in {VALID_TIME_UNITS}")
                    return False
                time_interval = positive_int(flow.get("timeInterval"))
                if time_interval is None:
                    print(
                        f"  FAIL: {where} quota flow needs timeInterval to be a positive integer "
                        f"(got {flow.get('timeInterval')!r})"
                    )
                    return False
            desc = f"{flow['name']} ({mode}"
            if mode == "quota":
                desc += f": {rate_limit}/{time_interval}{flow['timeUnit'][0]}"
            desc += ")"
            print(f"  rule OK: {desc} -> {paths}")
    print("  PASS")
    return True


def run_check(fn, *args) -> bool:
    """Run one check so that any unexpected error becomes a readable FAIL
    instead of a traceback.
    """
    try:
        return fn(*args)
    except Exception as e:  # noqa: BLE001 - the script must always exit cleanly
        print(f"  FAIL: unexpected error: {type(e).__name__}: {e}")
        return False


def main() -> int:
    parser = argparse.ArgumentParser(description="Verify rate limiting example configs")
    parser.add_argument("--simple-json", default=DEFAULT_SIMPLE_JSON, help="simple provider user config JSON")
    parser.add_argument("--olc-dir", default=DEFAULT_OLC_DIR, help="olc provider config directory")
    args = parser.parse_args()

    results = [run_check(check_simple, args.simple_json), run_check(check_olc, args.olc_dir)]
    print()
    print("RESULT:", "ALL PASS" if all(results) else "FAILED")
    return 0 if all(results) else 1


if __name__ == "__main__":
    sys.exit(main())
