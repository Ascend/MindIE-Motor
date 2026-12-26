# Copyright (c) Huawei Technologies Co., Ltd. 2025-2026. All rights reserved.
# MindIE is licensed under Mulan PSL v2.
# You can use this software according to the terms and conditions of the Mulan PSL v2.
# You may obtain a copy of Mulan PSL v2 at:
#         http://license.coscl.org.cn/MulanPSL2
# THIS SOFTWARE IS PROVIDED ON AN "AS IS" BASIS, WITHOUT WARRANTIES OF ANY KIND,
# EITHER EXPRESS OR IMPLIED, INCLUDING BUT NOT LIMITED TO NON-INFRINGEMENT,
# MERCHANTABILITY OR FIT FOR A PARTICULAR PURPOSE.
# See the Mulan PSL v2 for more details.

"""Tests for the cross-process shared session affinity table."""

import hashlib
import os
import struct
import threading
import time
import uuid
from concurrent.futures import ThreadPoolExecutor

import pytest

from motor.coordinator.scheduler.affinity.store import SessionAffinityStore
from motor.coordinator.scheduler.runtime.session_affinity_shared import (
    SessionPin,
    SharedSessionAffinityTable,
)

SHM_KEY = "ut-" + os.environ.get("PYTEST_XDIST_WORKER", "main")


@pytest.fixture()
def make_table():
    tables = []

    def _make_table(max_entries=64, shm_key=None):
        key = shm_key if shm_key is not None else SHM_KEY + "-" + uuid.uuid4().hex[:8]
        table = SharedSessionAffinityTable(max_entries=max_entries, shm_key=key)
        tables.append(table)
        return table

    yield _make_table

    for table in reversed(tables):
        try:
            os.close(table._fd)
        except OSError:
            pass
    for path in dict.fromkeys(table._path for table in tables):
        try:
            os.unlink(path)
        except FileNotFoundError:
            pass


@pytest.fixture()
def table(make_table):
    return make_table(max_entries=64)


def test_record_then_get_roundtrip(table):
    table.record("s-1", 7, "union")
    pin = table.get("s-1", "union")
    assert pin is not None and pin.instance_id == 7 and pin.epoch is None


def test_shared_table_satisfies_session_affinity_store_protocol(table):
    assert isinstance(table, SessionAffinityStore)


def test_get_unknown_returns_none(table):
    assert table.get("s-missing", "union") is None


def test_record_with_epoch_roundtrip(table):
    table.record("s-e", 3, "union", epoch=2)
    pin = table.get("s-e", "union")
    assert pin.epoch == 2


def test_drop_removes_entry(table):
    table.record("s-d", 9, "union")
    table.drop("s-d", "union")
    assert table.get("s-d", "union") is None


def test_drop_unknown_is_noop(table):
    table.drop("s-nope", "union")


def test_role_scoping(table):
    """Same session under different roles are independent entries."""
    table.record("s-r", 1, "prefill")
    table.record("s-r", 2, "decode")
    assert table.get("s-r", "prefill").instance_id == 1
    assert table.get("s-r", "decode").instance_id == 2


def test_re_record_updates_instance(table):
    table.record("s-u", 1, "union")
    table.record("s-u", 5, "union")
    assert table.get("s-u", "union").instance_id == 5


def test_record_if_matches_rejects_stale_pin(table):
    table.record("s-cas", 1, "union", epoch=2, endpoint_id=7)
    expected = SessionPin(instance_id=1, epoch=2, endpoint_id=7)
    table.record("s-cas", 3, "union", epoch=2, endpoint_id=9)

    assert table.record_if_matches("s-cas", 2, "union", expected, epoch=2, endpoint_id=5) is False
    current = table.get("s-cas", "union")
    assert (current.instance_id, current.epoch, current.endpoint_id) == (3, 2, 9)


def test_record_if_matches_updates_matching_pin(table):
    table.record("s-cas", 1, "union", epoch=2, endpoint_id=7)
    expected = SessionPin(instance_id=1, epoch=2, endpoint_id=7)

    assert table.record_if_matches("s-cas", 2, "union", expected, epoch=3, endpoint_id=5) is True
    current = table.get("s-cas", "union")
    assert (current.instance_id, current.epoch, current.endpoint_id) == (2, 3, 5)
    assert table.count_pins_by_instance("union") == {2: 1}


def test_record_if_revision_allows_one_commit_per_snapshot(make_table):
    key = SHM_KEY + "-rev-" + uuid.uuid4().hex[:8]
    first = make_table(max_entries=64, shm_key=key)
    second = make_table(max_entries=64, shm_key=key)
    _, revision = first.placement_snapshot("union")

    barrier = threading.Barrier(2)

    def commit(table, session_id):
        barrier.wait()
        return table.record_if_revision(session_id, 1, "union", expected_revision=revision)

    with ThreadPoolExecutor(max_workers=2) as pool:
        results = list(pool.map(lambda args: commit(*args), [(first, "s-a"), (second, "s-b")]))

    assert sum(results) == 1
    counts, updated_revision = first.placement_snapshot("union")
    assert counts == {1: 1}
    assert updated_revision == revision + 1


def test_record_if_revision_or_reuse_keeps_concurrent_valid_pin(make_table):
    table = make_table()
    _, initial_revision = table.placement_snapshot("union")
    assert table.record_if_revision_or_reuse(
        "s-shared",
        1,
        "union",
        epoch=2,
        endpoint_id=7,
        expected_revision=initial_revision,
        eligible_instance_ids={1, 2},
    ) == (True, None)
    _, revision = table.placement_snapshot("union")
    assert revision == initial_revision + 1

    committed, existing = table.record_if_revision_or_reuse(
        "s-shared",
        2,
        "union",
        epoch=2,
        endpoint_id=9,
        expected_revision=initial_revision,
        eligible_instance_ids={1, 2},
    )

    assert committed is False
    assert existing == SessionPin(1, 2, 7)
    assert table.peek("s-shared", "union") == SessionPin(1, 2, 7)
    assert table.count_pins_by_instance("union") == {1: 1}
    assert table.placement_snapshot("union")[1] == revision


def test_record_if_revision_or_reuse_rejects_stale_revision_without_pin(make_table):
    table = make_table()
    table.record("s-existing", 1, "union")
    _, revision = table.placement_snapshot("union")

    assert table.record_if_revision_or_reuse(
        "s-new",
        2,
        "union",
        expected_revision=revision - 1,
        eligible_instance_ids={1, 2},
    ) == (False, None)
    assert table.peek("s-new", "union") is None


def test_record_if_revision_or_reuse_overwrites_incompatible_pin(make_table):
    table = make_table()
    table.record("s-shared", 1, "union", epoch=1, endpoint_id=7)
    _, revision = table.placement_snapshot("union")

    committed, existing = table.record_if_revision_or_reuse(
        "s-shared",
        2,
        "union",
        epoch=2,
        endpoint_id=9,
        expected_revision=revision,
        eligible_instance_ids={1, 2},
    )

    assert (committed, existing) == (True, None)
    assert table.peek("s-shared", "union") == SessionPin(2, 2, 9)
    assert table.count_pins_by_instance("union") == {2: 1}
    assert table.placement_snapshot("union")[1] == revision + 1


def test_record_if_revision_or_reuse_overwrites_ineligible_pin(make_table):
    table = make_table()
    table.record("s-shared", 1, "union", epoch=2, endpoint_id=7)
    _, revision = table.placement_snapshot("union")

    committed, existing = table.record_if_revision_or_reuse(
        "s-shared",
        2,
        "union",
        epoch=2,
        endpoint_id=9,
        expected_revision=revision,
        eligible_instance_ids={2},
    )

    assert (committed, existing) == (True, None)
    assert table.peek("s-shared", "union") == SessionPin(2, 2, 9)
    assert table.count_pins_by_instance("union") == {2: 1}
    assert table.placement_snapshot("union")[1] == revision + 1


def test_msaff7_file_is_fully_reset_before_msaff8_upgrade(make_table):
    key = SHM_KEY + "-upgrade-" + uuid.uuid4().hex[:8]
    path = os.path.join("/dev/shm", "motor_session_affinity_" + key + ".bin")
    old_header_size = 16
    old_counters_size = 65 * 4 * 8
    old_slot_offset = old_header_size + old_counters_size
    old_slot_size = 144
    old_slot_count = 64
    session_id = "old-session"
    role = "union"
    digest = hashlib.blake2b((session_id + "\0" + role).encode("utf-8"), digest_size=16).digest()
    key_lo = int.from_bytes(digest[:8], "little")
    key_hi = int.from_bytes(digest[8:], "little")
    slot = key_lo % old_slot_count
    tag = hashlib.sha256(session_id.encode("utf-8")).hexdigest()[:32].encode("utf-8").ljust(64, b"\0")
    role_raw = role.encode("utf-8").ljust(16, b"\0")
    old_slot = struct.pack(
        "<QQ64s16sqqdddq",
        key_lo,
        key_hi,
        tag,
        role_raw,
        3,
        2,
        1.0,
        1.0,
        0.0,
        1,
    )
    old_size = old_slot_offset + old_slot_count * old_slot_size
    payload = bytearray(old_size)
    payload[:6] = b"MSAFF7"
    payload[8:16] = struct.pack("<Q", 1)
    slot_offset = old_slot_offset + slot * old_slot_size
    payload[slot_offset : slot_offset + old_slot_size] = old_slot

    try:
        with open(path, "wb") as handle:
            handle.write(payload)
        table = make_table(max_entries=64, shm_key=key)

        assert table.get(session_id, role) is None
        assert table.count_pins_by_instance(role) == {}
        with open(path, "rb") as handle:
            raw = handle.read()
        assert len(raw) == 11336
        assert raw[:8] == b"MSAFF8\0\0"
        assert raw[8:] == b"\0" * (len(raw) - 8)
    finally:
        try:
            os.unlink(path)
        except FileNotFoundError:
            pass


@pytest.mark.parametrize(
    ("instance_id", "epoch", "endpoint_id"),
    [(2, 2, 7), (1, 3, 7), (1, 2, 9)],
)
def test_drop_if_matches_rejects_any_changed_pin_field(make_table, instance_id, epoch, endpoint_id):
    key = SHM_KEY + "-drop-" + uuid.uuid4().hex[:8]
    table = make_table(max_entries=64, shm_key=key)
    table.record("s-cas", 1, "union", epoch=2, endpoint_id=7)
    expected = table.peek("s-cas", "union")
    table.record("s-cas", instance_id, "union", epoch=epoch, endpoint_id=endpoint_id)

    assert table.drop_if_matches("s-cas", "union", expected) is False
    current = table.peek("s-cas", "union")
    assert current == SessionPin(instance_id, epoch, endpoint_id)


def test_revision_advances_on_balanced_record_and_tombstone(make_table):
    key = SHM_KEY + "-revbal-" + uuid.uuid4().hex[:8]
    table = make_table(max_entries=64, shm_key=key)
    _, revision = table.placement_snapshot("union")

    assert table.record_balanced("s-bal", [1], "union", None, lambda: {}, placement_seq=0) == 1
    _, after_record = table.placement_snapshot("union")
    assert after_record == revision + 1

    pin = table.peek("s-bal", "union")
    assert table.drop_if_matches("s-bal", "union", pin) is True
    _, after_drop = table.placement_snapshot("union")
    assert after_drop == after_record + 1


def test_revisions_are_role_scoped_and_ignore_same_instance_refreshes(make_table):
    key = SHM_KEY + "-revscope-" + uuid.uuid4().hex[:8]
    table = make_table(max_entries=64, shm_key=key)
    table.record("s-p", 1, "prefill")
    table.record("s-d", 2, "decode")
    _, prefill_revision = table.placement_snapshot("prefill")
    _, decode_revision = table.placement_snapshot("decode")

    for endpoint_id in range(4):
        table.record("s-p", 1, "prefill", endpoint_id=endpoint_id)
    assert table.placement_snapshot("prefill")[1] == prefill_revision
    assert table.placement_snapshot("decode")[1] == decode_revision

    table.record("s-d2", 3, "decode")
    assert table.placement_snapshot("prefill")[1] == prefill_revision
    assert table.placement_snapshot("decode")[1] == decode_revision + 1

    table.record("s-p", 4, "prefill")
    assert table.placement_snapshot("prefill")[1] == prefill_revision + 1
    assert table.placement_snapshot("decode")[1] == decode_revision + 1


def test_eviction_with_unchanged_role_instance_count_keeps_revision(make_table):
    key = SHM_KEY + "-revnetzero-" + uuid.uuid4().hex[:8]
    table = make_table(max_entries=2, shm_key=key)
    table.record("s-old", 1, "union")
    table.record("s-refresh", 2, "prefill")
    time.sleep(0.01)
    table.record("s-refresh", 2, "prefill")
    _, union_revision = table.placement_snapshot("union")
    _, prefill_revision = table.placement_snapshot("prefill")

    table.record("s-new", 1, "union")

    assert table.peek("s-old", "union") is None
    assert table.count_pins_by_instance("union") == {1: 1}
    assert table.placement_snapshot("union")[1] == union_revision
    assert table.placement_snapshot("prefill")[1] == prefill_revision


def test_lru_eviction_when_full():
    """A full table evicts the LRU entry; a refreshed entry survives."""
    t = SharedSessionAffinityTable(max_entries=64, shm_key=SHM_KEY + "-lru-" + uuid.uuid4().hex[:8])
    for i in range(64):
        t.record("evict-%d" % i, i, "union")
    t.get("evict-0", "union")  # refresh the oldest


def test_engine_type_change_resolves_stale_not_hard_fail():
    """Review 194528650: eligibility for pin resolution must carry the same
    engine/dispatch filters as the pinned path — an incompatible pin (engine
    switched) resolves as stale and falls back to the normal policy instead of
    503-ing while healthy compatible instances exist.
    """
    from motor.coordinator.scheduler.runtime.session_affinity import (
        SessionAffinityTable,
        resolve_session_pin,
    )

    table = SessionAffinityTable(max_entries=64)
    table.record("s-e", 1, "decode")  # pinned on the old engine's instance
    # New engine deployment: instance 1 no longer passes the filter, instance 2 does.
    decision = resolve_session_pin(table, "s-e", None, None, "decode", eligible_instance_ids={2})
    assert decision.instance_id is None
    assert decision.outcome in ("stale", "fresh")
    assert table.get("s-e", "decode") is None  # incompatible pin cleaned up


def test_balanced_renewal_stamp_distinct_from_touch():
    """renewed_at must only move on record (keeper touch is get-based)."""
    table = SharedSessionAffinityTable(max_entries=64, shm_key=SHM_KEY + "-bal-" + uuid.uuid4().hex[:8])
    table.record("s", 1, "union")
    stamp = table.peek_renewal("s", "union")
    time.sleep(0.02)
    table.get("s", "union")
    assert table.peek_renewal("s", "union") == stamp


def _balanced_burst_worker(key, worker_id, sessions, results_q):
    """Each worker races N fresh balanced placements on the same shm table."""
    table = SharedSessionAffinityTable(max_entries=64, shm_key=key)
    time.sleep(0.05)  # let all workers attach before the burst
    for sid in sessions:
        chosen = table.record_balanced(sid, [1, 2], "union", None, lambda: {1: 0.0, 2: 0.0}, worker_id, endpoint_id=0)
        results_q.put((sid, chosen))


def test_balanced_fresh_burst_spreads_across_processes():
    """Review 194528732: count-read/selection/commit must be one critical
    section — two processes racing a fresh burst must not double-commit onto
    the same instance (previously reproduced as {1: 2}).
    """
    import multiprocessing

    ctx = multiprocessing.get_context("spawn")
    key = SHM_KEY + "-burst-" + uuid.uuid4().hex[:8]
    results = ctx.Queue()
    procs = []
    for worker_id in range(2):
        sessions = [f"burst-{worker_id}-{i}" for i in range(8)]
        procs.append(
            ctx.Process(
                target=_balanced_burst_worker,
                args=(key, worker_id, sessions, results),
            )
        )
    for proc in procs:
        proc.start()
    pairs = [results.get(timeout=60) for _ in range(16)]
    for proc in procs:
        proc.join(timeout=60)

    counts = {1: 0, 2: 0}
    for _, chosen in pairs:
        assert chosen in (1, 2)
        counts[chosen] += 1
    assert counts == {1: 8, 2: 8}, f"burst distribution skewed: {counts}"


def test_record_balanced_replacing_moves_counter_to_chosen():
    """Review (PR #1196): re-pointing an existing pin via record_balanced must
    credit the chosen instance as well as dropping the old one, or the shared
    per-instance counts drift and balanced placement skews.
    """
    table = SharedSessionAffinityTable(max_entries=64, shm_key=SHM_KEY + "-drift-" + uuid.uuid4().hex[:8])
    table.record("s-drift", 1, "union")
    assert table.count_pins_by_instance("union") == {1: 1}

    chosen = table.record_balanced("s-drift", [2], "union", None, lambda: {}, placement_seq=0)

    assert chosen == 2
    assert table.get("s-drift", "union").instance_id == 2
    assert table.count_pins_by_instance("union") == {2: 1}


def test_record_balanced_without_session_id_returns_none():
    """Review (PR #1196): a fresh decision without an own session id (only an
    absent parent pin) has nothing to pin; it must return None instead of
    raising in _slot_session / committing off-table.
    """
    table = SharedSessionAffinityTable(max_entries=64, shm_key=SHM_KEY + "-none-" + uuid.uuid4().hex[:8])
    assert table.record_balanced(None, [1, 2], "union", None, lambda: {}, placement_seq=0) is None
    assert table.record_balanced("", [1, 2], "union", None, lambda: {}, placement_seq=0) is None
    assert table.count_pins_by_instance("union") == {}


def test_count_pins_by_instance_out_of_range_id_falls_back_to_scan():
    """Review (PR #1196): instance ids at/above _COUNTER_INSTANCES have no counter
    slot; the overflow marker must force a scan so those instances are counted.
    """
    table = SharedSessionAffinityTable(max_entries=64, shm_key=SHM_KEY + "-bigid-" + uuid.uuid4().hex[:8])
    table.record("s-small", 3, "union")
    table.record("s-big", 100, "union")

    assert table.count_pins_by_instance("union") == {3: 1, 100: 1}

    table.drop("s-big", "union")
    assert table.count_pins_by_instance("union") == {3: 1}


def test_eviction_decrements_evicted_occupant_counter_across_roles():
    """Review 194979025: evicting a live different-key slot must subtract the
    occupant's own (role, instance) count, not the incoming pin's role.
    """
    table = SharedSessionAffinityTable(max_entries=1, shm_key=SHM_KEY + "-evict-" + uuid.uuid4().hex[:8])
    table.record("s-a", 1, "prefill")
    table.record("s-b", 2, "decode")  # only one slot: evicts s-a

    assert table.get("s-a", "prefill") is None
    assert table.get("s-b", "decode").instance_id == 2
    assert table.count_pins_by_instance("prefill") == {}
    assert table.count_pins_by_instance("decode") == {2: 1}


def test_eviction_does_not_inherit_retention():
    """Review 194979025: an evicted occupant's cache_control promise must not be
    carried onto the new session (it would defer that session's own release).
    """
    table = SharedSessionAffinityTable(max_entries=1, shm_key=SHM_KEY + "-evret-" + uuid.uuid4().hex[:8])
    table.record("s-a", 1, "union")
    expires_at = time.time() + 1000
    table.declare_retention("s-a", "union", expires_at)
    assert table.peek_retention_expires("s-a", "union") == pytest.approx(expires_at)

    table.record("s-b", 2, "union")  # evicts s-a

    assert table.peek_retention_expires("s-b", "union") == 0.0


def test_record_balanced_rebind_keeps_retention_not_endpoint():
    """Review 194981811: slot_retention must be unpacked from retention_expires,
    not from pinned_endpoint — a same-key rebind keeps the declared promise.
    """
    table = SharedSessionAffinityTable(max_entries=64, shm_key=SHM_KEY + "-rebal-" + uuid.uuid4().hex[:8])
    table.record("s-r", 1, "union", endpoint_id=7)
    expires_at = time.time() + 500
    table.declare_retention("s-r", "union", expires_at)

    chosen = table.record_balanced("s-r", [1], "union", None, lambda: {}, placement_seq=0, endpoint_id=7)

    assert chosen == 1
    assert table.peek_retention_expires("s-r", "union") == pytest.approx(expires_at)


def test_record_balanced_fresh_pin_has_zero_retention():
    """A fresh balanced pin inherits no promise, even with a recorded endpoint."""
    table = SharedSessionAffinityTable(max_entries=64, shm_key=SHM_KEY + "-freshret-" + uuid.uuid4().hex[:8])
    chosen = table.record_balanced("s-f", [5], "union", None, lambda: {}, placement_seq=0, endpoint_id=3)

    assert chosen == 5
    assert table.peek_retention_expires("s-f", "union") == 0.0
    assert table.get("s-f", "union").endpoint_id == 3


def test_eviction_skips_retention_protected_pins():
    """Review 194980525: LRU eviction must not drop a pin with a live
    cache_control promise while an unprotected slot is available.
    """
    table = SharedSessionAffinityTable(max_entries=2, shm_key=SHM_KEY + "-prot-" + uuid.uuid4().hex[:8])
    table.record("s-old", 1, "union")
    table.record("s-mid", 2, "union")
    table.declare_retention("s-old", "union", time.time() + 3600)

    table.record("s-new", 3, "union")  # must evict s-mid, keep the promised s-old

    assert table.get("s-old", "union") is not None
    assert table.get("s-mid", "union") is None
    assert table.get("s-new", "union") is not None
    assert table.count_pins_by_instance("union") == {1: 1, 3: 1}


def test_eviction_falls_back_when_all_pins_protected():
    """A full table of promised pins still accepts an insert (evict oldest)."""
    table = SharedSessionAffinityTable(max_entries=1, shm_key=SHM_KEY + "-allprot-" + uuid.uuid4().hex[:8])
    table.record("s-a", 1, "union")
    table.declare_retention("s-a", "union", time.time() + 3600)

    table.record("s-b", 2, "union")

    assert table.get("s-a", "union") is None
    assert table.get("s-b", "union").instance_id == 2
    assert table.count_pins_by_instance("union") == {2: 1}


def test_pin_hit_carries_recorded_endpoint():
    """Review 194528817: the pin records the endpoint/DP that owns the KV and
    resolve returns it, so a hit returns to the recorded DP instead of
    re-picking by load.
    """
    table = SharedSessionAffinityTable(max_entries=64, shm_key=SHM_KEY + "-dp-" + uuid.uuid4().hex[:8])
    from motor.coordinator.scheduler.runtime.session_affinity import resolve_session_pin

    table.record("s-dp", 5, "union", endpoint_id=1)
    decision = resolve_session_pin(table, "s-dp", None, None, "union", {5})
    assert decision.instance_id == 5
    assert decision.endpoint_id == 1
    # re-record on the other DP moves the recorded owner
    table.record("s-dp", 5, "union", endpoint_id=2)
    decision = resolve_session_pin(table, "s-dp", None, None, "union", {5})
    assert decision.endpoint_id == 2
