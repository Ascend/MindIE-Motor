// Copyright (c) Huawei Technologies Co., Ltd. 2025-2026. All rights reserved.
// MindIE is licensed under Mulan PSL v2.
// You can use this software according to the terms and conditions of the Mulan PSL v2.
// You may obtain a copy of Mulan PSL v2 at:
//         http://license.coscl.org.cn/MulanPSL2
// THIS SOFTWARE IS PROVIDED ON AN "AS IS" BASIS, WITHOUT WARRANTIES OF ANY KIND,
// EITHER EXPRESS OR IMPLIED, INCLUDING BUT NOT LIMITED TO NON-INFRINGEMENT,
// MERCHANTABILITY OR FIT FOR A PARTICULAR PURPOSE.
// See the Mulan PSL v2 for more details.

//! A slot is never copied. Mgmt invalidates its old lifetime before publishing a new one.
//! The CAS expected value always includes the lifetime, even on release and retry.

use crate::{error, layout, LoadedEntry, ScoreEntry};
use portable_atomic::AtomicU128;
use std::sync::atomic::{AtomicU64, Ordering::*};

const VALID: u128 = 1 << 127;
const BLOCKED: u128 = 1 << 126;
const TAG_MAX: u32 = (1 << 30) - 1;
const IDENTITY: u128 = u128::MAX << 96;

#[repr(C, align(64))]
#[derive(Default)]
pub(crate) struct Slot {
    ids: AtomicU64,
    role_generation: AtomicU64,
    ledger: AtomicU128,
    stats: AtomicU128,
    _padding: [u8; 16],
}

const _: () = assert!(std::mem::size_of::<Slot>() == layout::ENTRY_SIZE);

#[derive(Clone, Copy, Default)]
pub(crate) struct Member {
    pub iid: i32,
    pub eid: i32,
    pub role: u8,
    pub generation: u32,
    pub flags: u8,
    pub seed: f64,
}

impl Member {
    pub fn hole(self) -> bool {
        self.iid == 0 && self.eid == 0 && self.flags & layout::FLAG_VALID == 0
    }

    pub fn ids(self) -> u64 {
        self.iid as u32 as u64 | ((self.eid as u32 as u64) << 32)
    }

    fn metadata(self) -> u64 {
        self.role as u64 | ((self.generation as u64) << 32)
    }
}

fn tag(word: u128) -> u32 {
    (word >> 96) as u32 & TAG_MAX
}

impl Slot {
    // update() checks VALID and the original tag in the same word as tokens.
    pub fn matches_ids(&self, expected: u64) -> bool {
        self.ids.load(Acquire) == expected
    }

    pub fn live_ids(&self) -> Option<u64> {
        (self.ledger.load(Acquire) & VALID != 0).then(|| self.ids.load(Acquire))
    }

    // Only the membership writer changes metadata and tags. Worker CAS cannot
    // invalidate the result of this preflight while the snapshot is staged.
    pub fn can_publish(&self, member: Member) -> bool {
        member.hole() || tag(self.ledger.load(Acquire)) < TAG_MAX || self.same_member(member)
    }

    fn same_member(&self, member: Member) -> bool {
        self.live_ids() == Some(member.ids())
            && self.role_generation.load(Acquire) == member.metadata()
    }

    pub fn invalidate(&self) {
        let last = tag(self.ledger.load(Acquire));
        self.ledger.store((last as u128) << 96, Release);
    }

    pub fn publish(&self, member: Member) {
        if member.hole() {
            self.invalidate();
            return;
        }
        let blocked = member.flags & layout::FLAG_BLOCKED != 0;
        if self.same_member(member) {
            self.set_blocked(blocked);
            return;
        }
        self.invalidate();
        let next = tag(self.ledger.load(Acquire)) as u128 + 1;
        self.stats.store(next << 64, Release);
        self.ids.store(member.ids(), Release);
        self.role_generation.store(member.metadata(), Release);
        let seed = if member.seed.is_finite() && member.seed > 0.0 {
            member.seed
        } else {
            0.0
        };
        self.ledger.store(
            VALID | if blocked { BLOCKED } else { 0 } | (next << 96) | seed.to_bits() as u128,
            Release,
        );
    }

    pub fn set_blocked(&self, blocked: bool) {
        if (self.ledger.load(Acquire) & BLOCKED != 0) == blocked {
            return;
        }
        if blocked {
            self.ledger.fetch_or(BLOCKED, AcqRel);
        } else {
            self.ledger.fetch_and(!BLOCKED, AcqRel);
        }
    }

    pub fn score(&self) -> ScoreEntry {
        let word = self.ledger.load(Acquire);
        let ids = self.ids.load(Acquire);
        let meta = self.role_generation.load(Acquire);
        let mut flags = 0;
        if word & VALID != 0 {
            // Publishing invalidates the old ledger before storing either identity field.
            // If either field came from a replacement, this load must see the invalidation
            // or a newer tag. Same-tag workload CAS updates do not change slot identity.
            let after = self.ledger.load(Acquire);
            if after & VALID == 0 || tag(after) != tag(word) {
                return ScoreEntry::default();
            }
            flags |= layout::FLAG_VALID;
        }
        if word & BLOCKED != 0 {
            flags |= layout::FLAG_BLOCKED;
        }
        ScoreEntry {
            instance_id: ids as i32,
            endpoint_id: (ids >> 32) as i32,
            role: meta as u8,
            flags,
            generation: (meta >> 32) as u32,
            slot_tag: tag(word),
            request_count: (word >> 64) as u32,
            active_tokens: f64::from_bits(word as u64),
        }
    }

    pub fn read(&self) -> LoadedEntry {
        let mut score = self.score();
        let mut total_requests = 0;
        if score.flags & layout::FLAG_VALID != 0 {
            let stats = self.stats.load(Acquire);
            if stats >> 64 == score.slot_tag as u128 {
                total_requests = stats as u64;
            } else {
                // Concurrent retirement. Never expose a replacement's total.
                score.flags = 0;
            }
        }
        LoadedEntry {
            score,
            total_requests,
        }
    }

    fn bump_total(&self, expected_tag: u32) {
        let mut old = self.stats.load(Acquire);
        while old >> 64 == expected_tag as u128 && old as u64 != u64::MAX {
            match self
                .stats
                .compare_exchange_weak(old, old + 1, AcqRel, Acquire)
            {
                Ok(_) => return,
                Err(actual) => old = actual,
            }
        }
    }

    pub fn update(
        &self,
        expected_tag: u32,
        expected: Option<f64>,
        expected_count: Option<u32>,
        delta: f64,
    ) -> (i32, u64) {
        let mut old = self.ledger.load(Acquire);
        let mut retries = 0;
        loop {
            if old & VALID == 0 || tag(old) != expected_tag {
                return (error::SLOT_INVALID, 0);
            }
            let bits = old as u64;
            let tokens = f64::from_bits(bits);
            let count = (old >> 64) as u32;
            let (next, rc) = if let Some(load) = expected {
                if old & BLOCKED != 0 {
                    return (error::BLOCKED, bits);
                }
                if bits != load.to_bits()
                    || expected_count.is_some_and(|n| n != count)
                    || retries >= 8
                {
                    return (error::CHANGED, bits);
                }
                let next = tokens + delta;
                if !next.is_finite() || count == u32::MAX {
                    return (error::OVERFLOW, bits);
                }
                (next, count + 1)
            } else {
                if count == 0 {
                    return (error::BAD_ARG, bits);
                }
                ((tokens - delta).max(0.0), count - 1)
            };
            let new = (old & IDENTITY) | ((rc as u128) << 64) | next.to_bits() as u128;
            match self.ledger.compare_exchange(old, new, AcqRel, Acquire) {
                Ok(_) => {
                    if expected.is_some() {
                        self.bump_total(expected_tag);
                    }
                    return (error::OK, next.to_bits());
                }
                Err(actual) => {
                    old = actual;
                    retries += 1u64;
                }
            }
        }
    }
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn replacement_between_read_and_cas_rejects_identical_load_and_late_metric() {
        let slot = Slot::default();
        let a = Member {
            iid: 1,
            ..Member::default()
        };
        slot.publish(a);
        let observed = slot.ledger.load(Acquire);
        let proposed = observed | (1 << 64) | 40.0f64.to_bits() as u128;
        slot.publish(Member { iid: 2, ..a });
        assert!(slot
            .ledger
            .compare_exchange(observed, proposed, AcqRel, Acquire)
            .is_err());
        slot.bump_total(tag(observed));
        let b = slot.read();
        assert_eq!(
            (
                b.score.instance_id,
                b.score.slot_tag,
                b.score.active_tokens,
                b.score.request_count,
                b.total_requests
            ),
            (2, 2, 0.0, 0, 0)
        );
        slot.publish(a);
        assert_eq!(slot.update(1, Some(0.0), None, 40.0).0, error::SLOT_INVALID);
        assert_eq!(slot.score().slot_tag, 3);
    }

    #[test]
    fn counters_never_wrap_or_carry_into_identity() {
        let slot = Slot::default();
        let a = Member {
            iid: 1,
            ..Member::default()
        };
        slot.publish(a);
        slot.stats.store((1 << 64) | u64::MAX as u128, Release);
        assert_eq!(slot.update(1, Some(0.0), Some(0), 0.0).0, error::OK);
        assert_eq!(slot.read().total_requests, u64::MAX);
        slot.ledger.fetch_or((u32::MAX as u128) << 64, AcqRel);
        assert_eq!(slot.update(1, Some(0.0), None, 0.0).0, error::OVERFLOW);
        assert_eq!(slot.score().slot_tag, 1);
        slot.ledger.store((TAG_MAX as u128) << 96, Release);
        assert!(!slot.can_publish(a));
    }

    #[test]
    fn concurrent_publish_never_exposes_torn_valid_score_or_metrics() {
        use std::sync::{
            atomic::{AtomicBool, Ordering},
            Barrier,
        };

        let slot = Slot::default();
        let done = AtomicBool::new(false);
        let start = Barrier::new(2);
        std::thread::scope(|scope| {
            scope.spawn(|| {
                start.wait();
                for round in 1u32..=200_000 {
                    slot.publish(Member {
                        iid: round as i32,
                        eid: (round * 10) as i32,
                        role: (round % 4) as u8,
                        generation: round,
                        flags: layout::FLAG_VALID,
                        seed: round as f64,
                    });
                }
                done.store(true, Ordering::Release);
            });

            let check = |entry: ScoreEntry| {
                if entry.flags & layout::FLAG_VALID != 0 {
                    let round = entry.instance_id as u32;
                    assert_eq!(entry.endpoint_id, (round * 10) as i32);
                    assert_eq!(entry.role, (round % 4) as u8);
                    assert_eq!(entry.generation, round);
                    assert_eq!(entry.active_tokens, round as f64);
                    assert_eq!(entry.slot_tag, round);
                }
            };
            start.wait();
            while !done.load(Ordering::Acquire) {
                check(slot.score());
                check(slot.read().score);
            }
            let last = slot.score();
            assert_eq!(last.flags, layout::FLAG_VALID);
            assert_eq!(last.generation, 200_000);
            check(last);
        });
    }
}
