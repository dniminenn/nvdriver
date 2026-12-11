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
