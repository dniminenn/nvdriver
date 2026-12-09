#!/usr/bin/env python3
"""Exercise real UVM retirement/admission methods with failed-retirement fixtures."""
import argparse
from pathlib import Path
import subprocess
import tempfile
from test_ga10x_firmware_request import extract_item

FIXTURE = r'''
#![allow(dead_code)]
use core::ptr;
#[derive(Clone, Copy, Debug, PartialEq, Eq)]
struct NvStatus(u32);
mod status {use super::NvStatus;pub const OK:NvStatus=NvStatus(0);pub const INVALID_STATE:NvStatus=NvStatus(0x40);pub const TIMEOUT:NvStatus=NvStatus(0x65);}
mod nv_rs_core {pub mod rmapi {pub mod status {pub use crate::status::TIMEOUT;}}}
#[derive(Clone, Copy, Debug, Default, PartialEq, Eq)]
@HOLD@
@HOLD_IMPL@
static mut INVALIDATED:bool=true;
static mut RETIRED:bool=true;
mod rmapi_node {
 pub mod memory_os {pub struct KernelOs;}
 pub unsafe fn flush_gpu_tlb_checked(_:u32,_:u64)->bool {unsafe{super::INVALIDATED}}
}
mod uflush {
 use super::{NvStatus,status};
 pub fn begin_unmap(_:&(),pending:&mut bool,_:u64,_:u64){*pending=true;}
 pub fn finish_unmap(_:&mut (),pending:&mut bool,_:&mut super::rmapi_node::memory_os::KernelOs,_:u32,_:(u64,u64),invalidated:Result<(),NvStatus>)->Result<(),NvStatus>{
  invalidated?;if !unsafe{super::RETIRED}{return Err(status::TIMEOUT)}*pending=false;Ok(())
 }
}
struct SysmemPageTree {active:bool,token:u64,hold:TreeHold,l2_pending:bool,cached:(),gpu_id:u32,root_phys:u64,cleared:u64}
impl SysmemPageTree {
 fn unmap_range(&mut self,_:u64,bytes:u64){self.cleared+=bytes;}
 @ACCEPTS@
 @UNMAP@
}
static mut PAGE_TREES:Vec<SysmemPageTree>=Vec::new();
@FIND@
@FIND_MAPPING@
fn setup(hold:TreeHold,pending:bool) {
 unsafe{*ptr::addr_of_mut!(PAGE_TREES)=vec![SysmemPageTree{active:true,token:7,hold,l2_pending:pending,cached:(),gpu_id:1,root_phys:4096,cleared:0}];INVALIDATED=true;RETIRED=true;}
}
#[test]
fn active_and_missing_tree_contracts() {
 for hold in [TreeHold::Normal,TreeHold::Unstopped] {
  setup(hold,false);assert!(find_tree_for_mapping_mut(7,status::INVALID_STATE).is_ok());
 }
 assert_eq!(find_tree_for_mapping_mut(8,status::OK).err(),Some(status::OK));
 assert_eq!(find_tree_for_mapping_mut(8,status::INVALID_STATE).err(),Some(status::INVALID_STATE));
 find_tree_mut(7).unwrap().active=false;
 assert!(find_tree_for_mapping_mut(7,status::INVALID_STATE).is_err());
}
#[test]
fn kept_and_pending_trees_refuse_maps_but_remain_findable_for_cleanup() {
 for (hold,pending) in [(TreeHold::Kept,false),(TreeHold::Kept,true),(TreeHold::Normal,true)] {
  setup(hold,pending);
  assert_eq!(find_tree_for_mapping_mut(7,status::OK).err(),Some(status::INVALID_STATE));
  assert!(find_tree_mut(7).is_some());
 }
 find_tree_mut(7).unwrap().token=0;
 assert!(find_tree_mut(7).is_none());
 assert!(find_tree_for_mapping_mut(7,status::INVALID_STATE).is_err());
}
#[test]
fn partial_map_cleanup_failure_blocks_remap_even_after_a_successful_retry() {
 for fail_tlb in [false,true] {
  setup(TreeHold::Normal,false);
  assert!(find_tree_for_mapping_mut(7,status::INVALID_STATE).is_ok());
  unsafe{INVALIDATED=!fail_tlb;RETIRED=fail_tlb;}
  let tree=find_tree_mut(7).unwrap();
  assert_eq!(tree.unmap_retiring(0x10000,8192,4096),Err(status::TIMEOUT));
  assert_eq!(tree.cleared,4096);assert_eq!(tree.hold,TreeHold::Kept);assert!(tree.l2_pending);
  assert_eq!(find_tree_for_mapping_mut(7,status::OK).err(),Some(status::INVALID_STATE));
  unsafe{INVALIDATED=true;RETIRED=true;}
  assert_eq!(find_tree_mut(7).unwrap().unmap_retiring(0x10000,8192,0),Ok(()));
  assert!(!find_tree_mut(7).unwrap().l2_pending);
  assert_eq!(find_tree_for_mapping_mut(7,status::OK).err(),Some(status::INVALID_STATE));
 }
}
'''


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--rustc', default='rustc')
    args = parser.parse_args()
    root = Path(__file__).resolve().parents[1]
    source = (root / 'src/nvidia/kernel/uvm_node.rs').read_text()
    hold = (root / 'src/nvidia/src/uvm/channel_stop.rs').read_text()
    writers = ('map_external', 'map_channel_resource', 'semaphore_pool_map_user',
               'map_sked_reflected', 'managed_prefetch_gpu')
    for name in writers:
        body = extract_item(source, rf'^    fn {name}\(')
        if 'find_tree_for_mapping_mut(' not in body or 'find_tree_mut(' in body:
            raise RuntimeError(f'{name} bypasses mapping admission')
    for name in ('unmap_external', 'destroy_gpu_va_space', 'unmap_channel_resource',
                 'semaphore_pool_unmap_user', 'unmap_sked_reflected', 'managed_unmap_gpu'):
        body = extract_item(source, rf'^    fn {name}\(')
        if 'find_tree_for_mapping_mut(' in body:
            raise RuntimeError(f'{name} hides retirement retries')
    for name in ('write_pte_4k', 'write_pte_2m'):
        body = extract_item(source, rf'^    fn {name}\(')
        if body.index('!self.accepts_mappings()') > body.index('self.indices('):
            raise RuntimeError(f'{name} admits PTE writes before the guard')
    for name in ('takes_owner_mappings',):
        if '.accepts_mappings()' not in extract_item(source, rf'^fn {name}\('):
            raise RuntimeError(f'{name} bypasses mapping admission')
    fault = extract_item(source, r'^    fn map_fault_page\(')
    if 'if !tree.accepts_mappings()' not in fault:
        raise RuntimeError('fault mapper bypasses mapping admission')
    fixture = FIXTURE
    items = {
        '@ACCEPTS@': (source, r'^    fn accepts_mappings\('),
        '@UNMAP@': (source, r'^    fn unmap_retiring\('),
        '@FIND@': (source, r'^fn find_tree_mut\('),
        '@FIND_MAPPING@': (source, r'^fn find_tree_for_mapping_mut\('),
        '@HOLD@': (hold, r'^pub enum TreeHold\b'),
        '@HOLD_IMPL@': (hold, r'^impl TreeHold\b'),
    }
    for marker, (text, pattern) in items.items():
        fixture = fixture.replace(marker, extract_item(text, pattern))
    with tempfile.TemporaryDirectory() as tmp:
        rust = Path(tmp) / 'admission.rs'
        executable = Path(tmp) / 'admission'
        rust.write_text(fixture)
        subprocess.run([args.rustc, '--edition=2021', '--test', '-Dwarnings', str(rust),
                        '-o', str(executable)], check=True, timeout=60)
        subprocess.run([str(executable), '--test-threads=1'], check=True, timeout=30)
    print('PASS failed-retirement remap admission and cleanup reachability')


if __name__ == '__main__':
    main()
