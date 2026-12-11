#!/usr/bin/env python3
"""Exercise the production BAR1 bind method with failed status reads."""
import argparse
from pathlib import Path
import subprocess
import tempfile
from test_ga10x_firmware_request import extract_item

# Kernel-only Ga10xMem cannot be linked into a userspace test. Extract its method
# and the shared core predicate; model only MMIO, WC flush and the bounded clock.
FIXTURE = r'''
#![allow(dead_code)]
use std::cell::Cell;
const EIO:i32=-5;
const ETIMEDOUT:i32=-110;
mod nv_rs_core { pub mod gpu { pub mod gr_golden { @PRI@ } } }
mod ga10x_gsp {
    pub fn poll_busy(_:u64, mut ready:impl FnMut()->bool)->bool {
        (0..3).any(|_| ready())
    }
}
unsafe fn nv_rs_pci_context_wc_flush() {}
struct Regs { statuses:Vec<u32>, reads:Cell<usize>, writes:Cell<u32> }
impl Regs {
    fn rd(&self, reg:u32)->u32 {
        if reg==0xb80f40 { return 0x80000001; }
        assert_eq!(reg,0xb80f50);
        let i=self.reads.get(); self.reads.set(i+1);
        self.statuses[i.min(self.statuses.len()-1)]
    }
    fn wr(&self, reg:u32, value:u32) {
        assert_eq!((reg,value),(0xb80f40,0x80000001));
        self.writes.set(self.writes.get()+1);
    }
}
struct Info { fb_length:u64, bar1_pde:u64 }
struct Mem { regs:Regs, info:Info }
impl Mem {
    fn new(statuses:Vec<u32>)->Self {
        Self { regs:Regs {statuses,reads:Cell::new(0),writes:Cell::new(0)},
               info:Info {fb_length:1<<30,bar1_pde:0x2000} }
    }
    fn rd32(&self, pa:u64)->u32 {
        match pa {0x1204=>0,0x1200=>0x2000,_=>panic!("unexpected PDB read")}
    }
    @REBIND@
}
#[test]
fn pri_or_bus_loss_is_not_bind_completion() {
    for status in [0xbad0_0000,0xbadf_1100,0xbadf_5040,u32::MAX] {
        let m=Mem::new(vec![status]);
        assert_eq!(m.rebind_bar1(),Err(EIO));
        assert_eq!(m.regs.reads.get(),1);
        assert_eq!(m.regs.writes.get(),1);
    }
}
#[test]
fn error_after_busy_is_still_not_completion() {
    let m=Mem::new(vec![3,0xbadf_1100]);
    assert_eq!(m.rebind_bar1(),Err(EIO));
    assert_eq!(m.regs.reads.get(),2);
}
#[test]
fn valid_idle_and_busy_timeout_are_unchanged() {
    assert_eq!(Mem::new(vec![0]).rebind_bar1(),Ok(()));
    assert_eq!(Mem::new(vec![3,0]).rebind_bar1(),Ok(()));
    assert_eq!(Mem::new(vec![3]).rebind_bar1(),Err(ETIMEDOUT));
}
'''

def main():
    parser=argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--rustc',default='rustc')
    args=parser.parse_args()
    root=Path(__file__).resolve().parents[1]
    bind=extract_item((root/'src/nvidia/kernel/ga10x_mem.rs').read_text(),r'^    fn rebind_bar1\(')
    pri=extract_item((root/'src/nvidia/src/gpu/bar0_poll.rs').read_text(),r'^pub const fn is_pri_fault_word\(').replace('is_pri_fault_word','is_pri_error')
    with tempfile.TemporaryDirectory() as tmp:
        src=Path(tmp)/'bind.rs'; binary=Path(tmp)/'bind-tests'
        src.write_text(FIXTURE.replace('@PRI@',pri).replace('@REBIND@',bind))
        subprocess.run([args.rustc,'--edition=2021','--test','-Dwarnings',str(src),'-o',str(binary)],check=True,timeout=60)
        subprocess.run([str(binary)],check=True,timeout=10)

if __name__=='__main__':
    main()
