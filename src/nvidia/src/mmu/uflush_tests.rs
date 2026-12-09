extern crate std;
use super::*;
use std::vec;
use std::vec::Vec;

/// Registers answer busy for `busy[reg]` reads, then idle; `lost` reads all ones.
struct Fake {
    log: Vec<(char, u32, u32)>,
    busy: [(u32, u32); 2],
    lost: Option<u32>,
    error_value: u32,
    sysmembar: Result<(), FlushError>,
    deadline_polls: u32,
    polls: u32,
}

impl Fake {
    fn new() -> Self {
        Self {
            log: Vec::new(),
            busy: [(L2_FLUSH_DIRTY, 0), (VF_L2_SYSMEM_INVALIDATE, 0)],
            lost: None,
            error_value: u32::MAX,
            sysmembar: Ok(()),
            deadline_polls: 4,
            polls: 0,
        }
    }
    fn busy_for(mut self, reg: u32, reads: u32) -> Self {
        for slot in self.busy.iter_mut() {
            if slot.0 == reg {
                slot.1 = reads;
            }
        }
        self
    }
    fn writes(&self) -> Vec<u32> {
        self.log
            .iter()
            .filter(|e| e.0 == 'w')
            .map(|e| e.1)
            .collect()
    }
}

impl UflushIo for Fake {
    fn sysmembar(&mut self) -> Result<(), FlushError> {
        self.log.push(('m', 0, 0));
        self.sysmembar
    }
    fn read(&mut self, reg: u32) -> u32 {
        if self.lost == Some(reg) {
            return self.error_value;
        }
        let slot = self.busy.iter_mut().find(|s| s.0 == reg).unwrap();
        let value = if slot.1 > 0 {
            slot.1 -= 1;
            BUSY_MASK
        } else {
            0
        };
        self.log.push(('r', reg, value));
        value
    }
    fn write(&mut self, reg: u32, value: u32) {
        self.log.push(('w', reg, value));
    }
    fn start_deadline(&mut self) {
        self.log.push(('d', 0, 0));
        self.polls = 0;
    }
    fn expired(&mut self) -> bool {
        self.polls += 1;
        self.polls >= self.deadline_polls
    }
}

#[test]
fn sysmembar_then_dirty_flush_then_vf_invalidate_each_written_one() {
    let mut io = Fake::new()
        .busy_for(L2_FLUSH_DIRTY, 2)
        .busy_for(VF_L2_SYSMEM_INVALIDATE, 1);
    assert_eq!(evict_sysmem(&mut io), Ok(()));
    assert_eq!(io.log[0], ('m', 0, 0));
    assert_eq!(io.writes(), vec![L2_FLUSH_DIRTY, VF_L2_SYSMEM_INVALIDATE]);
    assert!(io.log.iter().filter(|e| e.0 == 'w').all(|e| e.2 == 1));
    // the invalidate is written only after the dirty flush reads idle
    let first_invalidate = io
        .log
        .iter()
        .position(|e| e == &('w', VF_L2_SYSMEM_INVALIDATE, 1))
        .unwrap();
    assert_eq!(io.log[first_invalidate - 1], ('r', L2_FLUSH_DIRTY, 0));
    assert_eq!(VF_L2_SYSMEM_INVALIDATE, 0xb8_0f00);
}

#[test]
fn failed_sysmembar_issues_no_cache_operation() {
    let mut io = Fake::new();
    io.sysmembar = Err(FlushError::Sysmembar);
    assert_eq!(evict_sysmem(&mut io), Err(FlushError::Sysmembar));
    assert!(io.writes().is_empty());
}

#[test]
fn dirty_flush_timeout_fails_and_skips_the_invalidate() {
    let mut io = Fake::new().busy_for(L2_FLUSH_DIRTY, 100);
    assert_eq!(
        evict_sysmem(&mut io),
        Err(FlushError::Timeout(L2_FLUSH_DIRTY))
    );
    assert_eq!(io.writes(), vec![L2_FLUSH_DIRTY]);
}

#[test]
fn invalidate_timeout_fails() {
    let mut io = Fake::new().busy_for(VF_L2_SYSMEM_INVALIDATE, 100);
    assert_eq!(
        evict_sysmem(&mut io),
        Err(FlushError::Timeout(VF_L2_SYSMEM_INVALIDATE))
    );
}

#[test]
fn all_ones_is_lost_not_idle_on_either_register() {
    for reg in [L2_FLUSH_DIRTY, VF_L2_SYSMEM_INVALIDATE] {
        let mut io = Fake::new();
        io.lost = Some(reg);
        assert_eq!(evict_sysmem(&mut io), Err(FlushError::Lost(reg)));
    }
}

#[test]
fn pri_error_with_clear_busy_bits_cannot_retire_either_register() {
    for reg in [L2_FLUSH_DIRTY, VF_L2_SYSMEM_INVALIDATE] {
        for value in [0xbad0_0000, 0xbadf_1100, 0xbadf_5040] {
            let mut io = Fake::new();
            io.lost = Some(reg);
            io.error_value = value;
            assert_eq!(evict_sysmem(&mut io), Err(FlushError::Lost(reg)));
            if reg == L2_FLUSH_DIRTY {
                assert_eq!(io.writes(), vec![L2_FLUSH_DIRTY]);
            }
        }
    }
}

#[test]
fn busy_reads_within_the_deadline_still_succeed() {
    let mut io = Fake::new().busy_for(L2_FLUSH_DIRTY, 3);
    assert_eq!(evict_sysmem(&mut io), Ok(()));
}

#[test]
fn one_deadline_covers_both_registers() {
    // per-register deadlines of 4 polls would let both finish
    let mut io = Fake::new()
        .busy_for(L2_FLUSH_DIRTY, 2)
        .busy_for(VF_L2_SYSMEM_INVALIDATE, 3);
    io.deadline_polls = 4;
    assert_eq!(
        evict_sysmem(&mut io),
        Err(FlushError::Timeout(VF_L2_SYSMEM_INVALIDATE))
    );
    assert_eq!(io.log.iter().filter(|e| e.0 == 'd').count(), 1);
    assert_eq!(io.log[..2], [('m', 0, 0), ('d', 0, 0)]);
}

#[test]
fn a_register_idle_on_the_read_after_the_deadline_still_succeeds() {
    let mut io = Fake::new().busy_for(L2_FLUSH_DIRTY, 4);
    io.deadline_polls = 4;
    assert_eq!(evict_sysmem(&mut io), Ok(()));
    let mut io = Fake::new().busy_for(L2_FLUSH_DIRTY, 5);
    io.deadline_polls = 4;
    assert_eq!(
        evict_sysmem(&mut io),
        Err(FlushError::Timeout(L2_FLUSH_DIRTY))
    );
}

#[derive(Default)]
struct Os {
    retire: Vec<Result<(), NvStatus>>,
    retires: usize,
    refuse_retain: bool,
    events: Vec<(&'static str, u64)>,
}

impl RetireOs for Os {
    fn retire(&mut self, _: u32) -> Result<(), NvStatus> {
        self.retires += 1;
        self.events.push(("retire", 0));
        if self.retire.is_empty() {
            Ok(())
        } else {
            self.retire.remove(0)
        }
    }
    fn retain(&mut self, token: u64) -> bool {
        self.events.push(("retain", token));
        !self.refuse_retain
    }
    fn release(&mut self, token: u64) {
        self.events.push(("release", token));
    }
    fn abandon(&mut self, _: u32, token: u64) {
        self.events.push(("abandon", token));
    }
}

struct Maps(Vec<CachedMap>, usize);

impl CachedMaps for Maps {
    fn maps(&self) -> &[CachedMap] {
        &self.0
    }
    fn set(&mut self, index: usize, map: CachedMap) {
        self.0[index] = map;
    }
    fn remove(&mut self, index: usize) {
        self.0.swap_remove(index);
    }
    fn push(&mut self, map: CachedMap) -> bool {
        if self.0.len() == self.1 {
            return false;
        }
        self.0.push(map);
        true
    }
}

const fn map(start: u64, end: u64, token: u64) -> CachedMap {
    CachedMap { start, end, token }
}

fn unmap(
    maps: &mut Maps,
    pending: &mut bool,
    os: &mut Os,
    base: u64,
    end: u64,
) -> Result<(), NvStatus> {
    begin_unmap(maps, pending, base, end);
    finish_unmap(maps, pending, os, 0, (base, end), Ok(()))
}

#[test]
fn a_failed_tlb_invalidate_retires_nothing_and_releases_nothing() {
    let mut maps = Maps(vec![map(0x1000, 0x3000, 7)], 8);
    let (mut os, mut pending) = (Os::default(), false);
    begin_unmap(&maps, &mut pending, 0x1000, 0x3000);
    let invalidated = Err(NvStatus(0x65));
    assert_eq!(
        finish_unmap(
            &mut maps,
            &mut pending,
            &mut os,
            0,
            (0x1000, 0x3000),
            invalidated
        ),
        Err(NvStatus(0x65))
    );
    assert!(pending);
    assert_eq!(os.retires, 0);
    assert_eq!(os.events, [("abandon", 7)]);
    assert!(maps.0.is_empty());
}

#[test]
fn an_owed_retirement_is_retried_by_an_unmap_of_uncached_memory() {
    let mut maps = Maps(vec![map(0x1000, 0x3000, 7), map(0x8000, 0x9000, 9)], 8);
    let mut os = Os {
        retire: vec![Err(NvStatus(0x65))],
        ..Os::default()
    };
    let mut pending = false;
    assert!(unmap(&mut maps, &mut pending, &mut os, 0x1000, 0x3000).is_err());
    // nothing cached in this range, but the owed retirement runs, and only then is token 9 still held
    assert_eq!(
        unmap(&mut maps, &mut pending, &mut os, 0x5000, 0x6000),
        Ok(())
    );
    assert_eq!(os.retires, 2);
    assert!(!pending);
    assert_eq!(maps.0, [map(0x8000, 0x9000, 9)]);
    assert!(!os.events.contains(&("release", 9)));
}

#[test]
fn a_retry_after_a_failed_tlb_invalidate_retires_once_it_is_confirmed() {
    let mut maps = Maps(vec![map(0x1000, 0x3000, 7)], 8);
    let (mut os, mut pending) = (Os::default(), false);
    begin_unmap(&maps, &mut pending, 0x1000, 0x3000);
    let failed = Err(NvStatus(0x65));
    assert!(finish_unmap(
        &mut maps,
        &mut pending,
        &mut os,
        0,
        (0x1000, 0x3000),
        failed
    )
    .is_err());
    begin_unmap(&maps, &mut pending, 0x1000, 0x3000);
    assert_eq!(
        finish_unmap(
            &mut maps,
            &mut pending,
            &mut os,
            0,
            (0x1000, 0x3000),
            Ok(())
        ),
        Ok(())
    );
    assert!(!pending);
    assert_eq!(os.events, [("abandon", 7), ("retire", 0)]);
}

#[test]
fn a_failed_tlb_invalidate_without_cached_memory_is_not_a_retirement_failure() {
    let mut maps = Maps(vec![map(0x1000, 0x3000, 7)], 8);
    let (mut os, mut pending) = (Os::default(), false);
    begin_unmap(&maps, &mut pending, 0x5000, 0x6000);
    let invalidated = Err(NvStatus(0x65));
    assert_eq!(
        finish_unmap(
            &mut maps,
            &mut pending,
            &mut os,
            0,
            (0x5000, 0x6000),
            invalidated
        ),
        Ok(())
    );
    assert!(os.events.is_empty());
}

#[test]
fn a_tree_takes_one_reference_per_allocation() {
    let (mut maps, mut os) = (Maps(vec![], 8), Os::default());
    assert!(track_map(&mut maps, &mut os, map(0x1000, 0x3000, 7)));
    assert!(track_map(&mut maps, &mut os, map(0x8000, 0x9000, 7)));
    assert!(track_map(&mut maps, &mut os, map(0x4000, 0x5000, 9)));
    assert_eq!(os.events, [("retain", 7), ("retain", 9)]);
}

#[test]
fn no_reference_or_no_room_means_volatile_ptes() {
    let (mut maps, mut os) = (
        Maps(vec![], 8),
        Os {
            refuse_retain: true,
            ..Os::default()
        },
    );
    assert!(!track_map(&mut maps, &mut os, map(0x1000, 0x2000, 7)));
    assert!(maps.0.is_empty());
    let (mut maps, mut os) = (Maps(vec![], 0), Os::default());
    assert!(!track_map(&mut maps, &mut os, map(0x1000, 0x2000, 7)));
    assert_eq!(os.events, [("retain", 7), ("release", 7)]);
}

#[test]
fn the_reference_goes_only_after_a_confirmed_retirement() {
    let (mut maps, mut os, mut pending) =
        (Maps(vec![map(0x1000, 0x3000, 7)], 8), Os::default(), false);
    assert_eq!(
        unmap(&mut maps, &mut pending, &mut os, 0x1000, 0x3000),
        Ok(())
    );
    assert_eq!(os.events, [("retire", 0), ("release", 7)]);
    assert!(!pending && maps.0.is_empty());
}

#[test]
fn an_unmap_without_cached_memory_retires_nothing() {
    let (mut maps, mut os, mut pending) =
        (Maps(vec![map(0x1000, 0x3000, 7)], 8), Os::default(), false);
    assert_eq!(
        unmap(&mut maps, &mut pending, &mut os, 0x3000, 0x5000),
        Ok(())
    );
    assert_eq!(os.retires, 0);
    assert_eq!(maps.0, [map(0x1000, 0x3000, 7)]);
}

#[test]
fn a_failed_retirement_abandons_the_pages_and_stays_pending() {
    let mut maps = Maps(
        vec![
            map(0x1000, 0x3000, 7),
            map(0x5000, 0x6000, 7),
            map(0x8000, 0x9000, 9),
        ],
        8,
    );
    let mut os = Os {
        retire: vec![Err(NvStatus(0x65))],
        ..Os::default()
    };
    let mut pending = false;
    assert_eq!(
        unmap(&mut maps, &mut pending, &mut os, 0x1000, 0x3000),
        Err(NvStatus(0x65))
    );
    assert!(pending);
    assert_eq!(os.events, [("retire", 0), ("abandon", 7)]);
    // the other record of the abandoned allocation goes too: no release ever follows for it
    assert_eq!(maps.0, [map(0x8000, 0x9000, 9)]);
}

#[test]
fn a_retry_retires_again_though_the_ptes_are_already_cleared() {
    let mut maps = Maps(vec![map(0x1000, 0x3000, 7)], 8);
    let mut os = Os {
        retire: vec![Err(NvStatus(0x65)), Ok(())],
        ..Os::default()
    };
    let mut pending = false;
    assert!(unmap(&mut maps, &mut pending, &mut os, 0x1000, 0x3000).is_err());
    // the records no longer cover the range; the pending state alone makes the retry retire
    assert_eq!(
        unmap(&mut maps, &mut pending, &mut os, 0x1000, 0x3000),
        Ok(())
    );
    assert_eq!(os.retires, 2);
    assert!(!pending);
    assert_eq!(os.events, [("retire", 0), ("abandon", 7), ("retire", 0)]);
}

#[test]
fn a_partial_unmap_keeps_the_reference_for_the_rest() {
    let (mut maps, mut os, mut pending) =
        (Maps(vec![map(0x1000, 0x5000, 7)], 8), Os::default(), false);
    assert_eq!(
        unmap(&mut maps, &mut pending, &mut os, 0x2000, 0x3000),
        Ok(())
    );
    let mut left = maps.0.clone();
    left.sort_by_key(|m| m.start);
    assert_eq!(left, [map(0x1000, 0x2000, 7), map(0x3000, 0x5000, 7)]);
    assert_eq!(
        unmap(&mut maps, &mut pending, &mut os, 0x1000, 0x2000),
        Ok(())
    );
    assert_eq!(
        unmap(&mut maps, &mut pending, &mut os, 0x4000, 0x5000),
        Ok(())
    );
    assert_eq!(maps.0, [map(0x3000, 0x4000, 7)]);
    assert!(!os.events.contains(&("release", 7)));
    assert_eq!(unmap(&mut maps, &mut pending, &mut os, 0, u64::MAX), Ok(()));
    assert_eq!(os.events.last(), Some(&("release", 7)));
}

#[test]
fn a_split_without_room_keeps_the_record_whole() {
    let (mut maps, mut os, mut pending) =
        (Maps(vec![map(0x1000, 0x5000, 7)], 1), Os::default(), false);
    assert_eq!(
        unmap(&mut maps, &mut pending, &mut os, 0x2000, 0x3000),
        Ok(())
    );
    assert_eq!(maps.0, [map(0x1000, 0x5000, 7)]);
    assert_eq!(os.events, [("retire", 0)]);
}
