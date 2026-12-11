#!/usr/bin/env python3
"""Exercise the production GA10x page-table writers on compressible video-memory mappings."""
import argparse
from pathlib import Path
import subprocess
import tempfile
from test_ga10x_firmware_request import extract_item

# Kernel-only Ga10xMem cannot be linked into a userspace test. Extract its page-table
# methods and the shared core PTE module; model only table memory and its allocator.
METHODS = [
    r'^    fn write_vram_run\(',
    r'^    fn refuse_4k_split\(',
    r'^    fn demote_2m_to_4k\(',
    r'^    fn demote_2m_to_64k\(',
    r'^    fn demote_64k_to_4k\(',
    r'^    fn prepare_small_pt_with_pd0\(',
    r'^    fn pde_child\(',
    r'^    fn fill_ptes\(',
    r'^    fn fill_sparse_table\(',
    r'^    fn ensure_pd0\(',
    r'^    fn ensure_pd1\(',
    r'^    fn find_pd0\(',
    r'^    pub fn leaf_kind\(',
    r'^    fn find_pd1\(',
    r'^    fn pd0_slot\(',
    r'^    pub fn map4k_range_vram_flags_tracked\(',
    r'^    pub\(crate\) fn unmap_split_check\(',
    r'^    pub fn unmap4k_range_opt\(',
]

FIXTURE = r'''
#![allow(dead_code)]
use std::cell::RefCell;
use std::collections::HashMap;
const EINVAL: i32 = -22;
const ENOMEM: i32 = -12;
pub mod rmapi {
    pub mod status {
        #[derive(Clone, Copy, Debug, PartialEq, Eq)]
        pub struct NvStatus(pub u32);
        pub const OK: NvStatus = NvStatus(0);
        pub const INVALID_ARGUMENT: NvStatus = NvStatus(0x1f);
    }
    pub mod memory {
        pub const fn is_turing_compressible_kind(kind: u8) -> bool {
            matches!(kind, 0x08..=0x0e)
        }
    }
}
pub use rmapi::status::NvStatus;
extern crate self as nv_rs_abi;
extern crate self as nv_rs_core;
pub mod mmu {
    #[path = "@COMPR@"]
    pub mod compr_pte;
}
use crate::mmu::compr_pte;
use crate::rmapi::memory::is_turing_compressible_kind;
const SPARSE_PDE: u64 = 0x8;
const SPARSE_PTE: u64 = 0x8;
const fn pde_vid(pa: u64) -> u64 {
    (pa >> 4) | 0x2
}
struct Mem {
    words: RefCell<HashMap<u64, u64>>,
    next: u64,
    budget: Option<u32>,
    pd0_cache: [(u64, u64, u64); 64],
    comptag_mode: u8,
}
const COMPTAG_RAW: u8 = 2;
impl Mem {
    fn new() -> Self {
        Mem { words: RefCell::new(HashMap::new()), next: 0x1000_0000, budget: None, pd0_cache: [(0, 0, 0); 64], comptag_mode: 1 }
    }
    fn rd64(&self, a: u64) -> u64 {
        *self.words.borrow().get(&a).unwrap_or(&0)
    }
    fn wr64(&self, a: u64, v: u64) {
        self.words.borrow_mut().insert(a, v);
    }
    fn alloc(&mut self, size: u64, _align: u64) -> Option<u64> {
        if let Some(b) = self.budget.as_mut() {
            if *b == 0 {
                return None;
            }
            *b -= 1;
        }
        let a = self.next;
        self.next += size;
        Some(a)
    }
    fn free(&mut self, _pa: u64, _size: u64) {}
    fn write_vram_ptes(&self, pt: u64, start: u64, pa: u64, step: u64, flags: u64, count: u64) -> Result<(), i32> {
        for i in 0..count {
            self.wr64(pt + (start + i) * 8, ((pa + i * step) >> 4) | flags);
        }
        Ok(())
    }
    fn zero_ptes(&self, pt: u64, start: u64, count: u64) {
        for i in 0..count {
            self.wr64(pt + (start + i) * 8, 0);
        }
    }
    @METHODS@
}
const VA: u64 = 0x2_0000_0000;
fn kind_of(e: u64) -> u8 { (e >> 56) as u8 }
fn pd0_of(m: &Mem, root: u64, va: u64) -> u64 { m.find_pd0(root, va).unwrap() }

#[test]
fn two_mib_page_is_one_leaf_with_kind_and_comptagline() {
    let mut m = Mem::new();
    let root = m.alloc(0x1000, 0x1000).unwrap();
    let pa = 0x4000_0000u64;
    m.map4k_range_vram_flags_tracked(root, VA, pa, 512, 0x09, false, false).unwrap();
    let pd0 = pd0_of(&m, root, VA);
    let low = m.rd64(pd0);
    assert_eq!(low, compr_pte::vram_pte(pa, 0x09, false, false));
    assert_eq!(kind_of(low), 0x09);
    assert_eq!((low >> 36) & 0xf_ffff, 1 + ((pa >> 16) & 0xf_ffff));
    assert_eq!(m.rd64(pd0 + 8), 0);
}

#[test]
fn sixty_four_k_pages_carry_one_comptagline_each() {
    let mut m = Mem::new();
    let root = m.alloc(0x1000, 0x1000).unwrap();
    let pa = 0x4001_0000u64;
    m.map4k_range_vram_flags_tracked(root, VA + 0x1_0000, pa, 48, 0x08, true, true).unwrap();
    let pd0 = pd0_of(&m, root, VA);
    let low = m.rd64(pd0);
    assert_eq!(low & 1, 0);
    let big = ((low >> 8) & ((1 << 46) - 1)) << 12;
    assert_eq!(m.rd64(big), 0);
    for i in 0..3u64 {
        let e = m.rd64(big + (1 + i) * 8);
        assert_eq!(e, compr_pte::vram_pte(pa + i * 0x1_0000, 0x08, true, true), "page {i}");
        assert_eq!(compr_pte::vram_pte_addr(e), pa + i * 0x1_0000);
    }
    assert_eq!(m.rd64(pd0 + 8), 0, "no 4 KiB table");
}

#[test]
fn unaligned_compressible_mappings_are_refused_before_any_write() {
    for (va, pa, pages) in [
        (VA + 0x1000, 0x4000_0000u64, 16u64),
        (VA, 0x4000_1000, 16),
        (VA, 0x4000_0000, 15),
    ] {
        let mut m = Mem::new();
        let root = m.alloc(0x1000, 0x1000).unwrap();
        let before = m.words.borrow().len();
        assert_eq!(m.map4k_range_vram_flags_tracked(root, va, pa, pages, 0x09, false, false), Err((EINVAL, 0)));
        assert_eq!(m.words.borrow().len(), before);
        assert_eq!(m.find_pd0(root, va), None);
    }
}

#[test]
fn compressible_pages_coexist_with_4k_pages_in_the_same_slot() {
    let mut m = Mem::new();
    let root = m.alloc(0x1000, 0x1000).unwrap();
    // 4 KiB uncompressed pages first, then a compressible 64 KiB page elsewhere in the 2 MiB slot.
    m.map4k_range_vram_flags_tracked(root, VA + 0x8000, 0x5000_8000, 2, 0x06, false, false).unwrap();
    m.map4k_range_vram_flags_tracked(root, VA + 0x4_0000, 0x4004_0000, 16, 0x09, false, false).unwrap();
    let pd0 = pd0_of(&m, root, VA);
    let small = ((m.rd64(pd0 + 8) >> 8) & ((1 << 46) - 1)) << 12;
    let big = ((m.rd64(pd0) >> 8) & ((1 << 46) - 1)) << 12;
    assert_eq!(kind_of(m.rd64(small + 8 * 8)), 0x06);
    assert_eq!(compr_pte::vram_pte_addr(m.rd64(small + 9 * 8)), 0x5000_9000);
    assert_eq!(m.rd64(big + 4 * 8), compr_pte::vram_pte(0x4004_0000, 0x09, false, false));
    // the small table holds nothing under the 64 KiB page
    for i in 0x40..0x50u64 {
        assert_eq!(m.rd64(small + i * 8), 0);
    }
}

#[test]
fn unmap_clears_whole_pages_and_refuses_to_split_a_compressible_leaf() {
    let mut m = Mem::new();
    let root = m.alloc(0x1000, 0x1000).unwrap();
    let pa = 0x4000_0000u64;
    m.map4k_range_vram_flags_tracked(root, VA, pa, 512, 0x09, false, false).unwrap();
    let pd0 = pd0_of(&m, root, VA);
    let leaf = m.rd64(pd0);
    // half of a 64 KiB page of the 2 MiB leaf would need 4 KiB compressible entries
    assert_eq!(m.unmap4k_range_opt(root, VA, 8, false), Err(EINVAL));
    assert_eq!(m.rd64(pd0), leaf);
    // whole 64 KiB pages split the leaf into 64 KiB entries; the rest keep address and comptagline
    assert_eq!(m.unmap4k_range_opt(root, VA + 0x1_0000, 32, false), Ok(()));
    let low = m.rd64(pd0);
    assert_eq!(low & 1, 0);
    let big = ((low >> 8) & ((1 << 46) - 1)) << 12;
    for i in 0..32u64 {
        let want = if (1..3).contains(&i) { 0 } else { compr_pte::vram_pte(pa + i * 0x1_0000, 0x09, false, false) };
        assert_eq!(m.rd64(big + i * 8), want, "entry {i}");
    }
    assert_eq!(m.rd64(pd0 + 8), 0, "no 4 KiB table");
    assert_eq!(m.unmap4k_range_opt(root, VA, 512, false), Ok(()));
    for i in 0..32u64 {
        assert_eq!(m.rd64(big + i * 8), 0, "entry {i}");
    }
    // a sparse range gets its sparse entries back
    m.map4k_range_vram_flags_tracked(root, VA + 0x20_0000, pa, 512, 0x09, false, false).unwrap();
    assert_eq!(m.unmap4k_range_opt(root, VA + 0x20_0000, 16, true), Ok(()));
    let big = ((m.rd64(pd0 + 16) >> 8) & ((1 << 46) - 1)) << 12;
    assert_eq!(m.rd64(big), SPARSE_PTE);
    assert_eq!(m.rd64(big + 8), compr_pte::vram_pte(pa + 0x1_0000, 0x09, false, false));
    assert_eq!(m.unmap4k_range_opt(root, VA + 0x20_0000, 512, false), Ok(()));
    // an exhausted allocator leaves the leaf whole
    m.map4k_range_vram_flags_tracked(root, VA + 0x40_0000, pa, 512, 0x09, false, false).unwrap();
    let leaf = m.rd64(pd0 + 32);
    m.budget = Some(0);
    assert_eq!(m.unmap4k_range_opt(root, VA + 0x40_0000, 16, false), Err(ENOMEM));
    assert_eq!(m.rd64(pd0 + 32), leaf);
    m.budget = None;
    assert_eq!(m.unmap4k_range_opt(root, VA + 0x40_0000, 512, false), Ok(()));
    assert_eq!(m.rd64(pd0 + 32), 0);

    // a refused end leaves the whole leaves before it mapped
    m.map4k_range_vram_flags_tracked(root, VA + 0x60_0000, pa, 1024, 0x09, false, false).unwrap();
    let (first, second) = (m.rd64(pd0 + 48), m.rd64(pd0 + 64));
    assert_eq!(m.unmap4k_range_opt(root, VA + 0x60_0000, 512 + 8, false), Err(EINVAL));
    assert_eq!((m.rd64(pd0 + 48), m.rd64(pd0 + 64)), (first, second));
    assert_eq!(m.unmap4k_range_opt(root, VA + 0x60_0000 + 0x8000, 1024 - 8, false), Err(EINVAL));
    assert_eq!((m.rd64(pd0 + 48), m.rd64(pd0 + 64)), (first, second));
    assert_eq!(m.unmap4k_range_opt(root, VA + 0x60_0000, 1024, false), Ok(()));
    assert_eq!((m.rd64(pd0 + 48), m.rd64(pd0 + 64)), (0, 0));

    // 64 KiB entries unmap one by one
    m.map4k_range_vram_flags_tracked(root, VA, pa, 32, 0x08, false, false).unwrap();
    let big = ((m.rd64(pd0) >> 8) & ((1 << 46) - 1)) << 12;
    assert_eq!(m.unmap4k_range_opt(root, VA, 16, false), Ok(()));
    assert_eq!(m.rd64(big), 0);
    assert_ne!(m.rd64(big + 8), 0);
    // half of a 64 KiB entry cannot be unmapped
    assert_eq!(m.unmap4k_range_opt(root, VA + 0x1_0000, 8, false), Err(EINVAL));
    assert_ne!(m.rd64(big + 8), 0);
    // nor can a range that ends in the middle of one: the entry before it stays
    m.map4k_range_vram_flags_tracked(root, VA, pa, 16, 0x08, false, false).unwrap();
    let entry = m.rd64(big);
    assert_eq!(m.unmap4k_range_opt(root, VA, 16 + 8, false), Err(EINVAL));
    assert_eq!(m.rd64(big), entry);
}

#[test]
fn leaf_kind_is_the_kind_in_the_entry_at_each_page_size() {
    let mut m = Mem::new();
    let root = m.alloc(0x1000, 0x1000).unwrap();
    assert_eq!(m.leaf_kind(root, VA), None);
    // 2 MiB leaf, 64 KiB entries, and 4 KiB entries next to a 64 KiB entry
    m.map4k_range_vram_flags_tracked(root, VA, 0x4000_0000, 512, 0x09, false, false).unwrap();
    m.map4k_range_vram_flags_tracked(root, VA + 0x20_0000, 0x4020_0000, 32, 0x08, false, false).unwrap();
    m.map4k_range_vram_flags_tracked(root, VA + 0x24_1000, 0x5000_1000, 2, 0x06, false, false).unwrap();
    assert_eq!(m.leaf_kind(root, VA), Some(0x09));
    assert_eq!(m.leaf_kind(root, VA + 0x1f_f000), Some(0x09));
    assert_eq!(m.leaf_kind(root, VA + 0x20_0000), Some(0x08));
    assert_eq!(m.leaf_kind(root, VA + 0x21_f000), Some(0x08));
    assert_eq!(m.leaf_kind(root, VA + 0x22_0000), None);
    assert_eq!(m.leaf_kind(root, VA + 0x24_0000), None);
    assert_eq!(m.leaf_kind(root, VA + 0x24_1000), Some(0x06));
    assert_eq!(m.leaf_kind(root, VA + 0x24_3000), None);
    assert_eq!(m.leaf_kind(root, VA + 0x40_0000), None);
    // an uncompressed view of compressible memory, as a kind override maps it, is not compressible
    m.unmap4k_range_opt(root, VA + 0x24_1000, 1, false).unwrap();
    assert_eq!(m.leaf_kind(root, VA + 0x24_1000), None);
    assert_eq!(m.leaf_kind(root, VA + 0x24_2000), Some(0x06));
    m.unmap4k_range_opt(root, VA, 16, true).unwrap();
    assert_eq!(m.leaf_kind(root, VA), None);
    assert_eq!(m.leaf_kind(root, VA + 0x1_0000), Some(0x09));
}

#[test]
fn failed_mapping_reports_the_written_prefix_and_rolls_back() {
    let mut m = Mem::new();
    let root = m.alloc(0x1000, 0x1000).unwrap();
    let pa = 0x4000_0000u64;
    // first slot: one 2 MiB leaf; second slot needs a Big-PT, and the allocator is exhausted
    m.map4k_range_vram_flags_tracked(root, VA + 0x40_0000, 0x6000_0000, 1, 0x06, false, false).unwrap();
    m.budget = Some(0);
    let r = m.map4k_range_vram_flags_tracked(root, VA, pa, 512 + 16, 0x09, false, false);
    assert_eq!(r, Err((ENOMEM, 512)));
    let pd0 = pd0_of(&m, root, VA);
    assert_eq!(kind_of(m.rd64(pd0)), 0x09);
    assert_eq!(m.unmap4k_range_opt(root, VA, 512, false), Ok(()));
    assert_eq!(m.rd64(pd0), 0);
}

#[test]
fn comptagline_is_rewritten_when_a_leaf_is_demoted_to_64k_pages() {
    let mut m = Mem::new();
    let root = m.alloc(0x1000, 0x1000).unwrap();
    let pa = 0x4000_0000u64;
    m.map4k_range_vram_flags_tracked(root, VA, pa, 512, 0x09, false, false).unwrap();
    let pd0 = pd0_of(&m, root, VA);
    let big = m.demote_2m_to_64k(pd0, 0).unwrap();
    for i in 0..32u64 {
        assert_eq!(m.rd64(big + i * 8), compr_pte::vram_pte(pa + i * 0x1_0000, 0x09, false, false), "entry {i}");
    }
}

#[test]
fn uncompressed_mappings_are_unchanged() {
    let mut m = Mem::new();
    let root = m.alloc(0x1000, 0x1000).unwrap();
    m.map4k_range_vram_flags_tracked(root, VA + 0x1000, 0x4000_1000, 3, 0x06, false, false).unwrap();
    let pd0 = pd0_of(&m, root, VA);
    let small = ((m.rd64(pd0 + 8) >> 8) & ((1 << 46) - 1)) << 12;
    for i in 1..4u64 {
        assert_eq!(m.rd64(small + i * 8), ((0x4000_0000 + i * 0x1000) >> 4) | 1 | (0x06u64 << 56));
    }
}
'''

def main():
    parser=argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--rustc',default='rustc')
    args=parser.parse_args()
    root=Path(__file__).resolve().parents[1]
    mem=(root/'src/nvidia/kernel/ga10x_mem.rs').read_text()
    methods='\n'.join(extract_item(mem,p) for p in METHODS)
    compr=root/'src/nvidia/src/mmu/compr_pte.rs'
    with tempfile.TemporaryDirectory() as tmp:
        src=Path(tmp)/'compressible_map.rs'; binary=Path(tmp)/'compressible-map-tests'
        src.write_text(FIXTURE.replace('@COMPR@',str(compr)).replace('@METHODS@',methods))
        subprocess.run([args.rustc,'--edition=2021','--test','-Dwarnings',str(src),'-o',str(binary)],check=True,timeout=120)
        subprocess.run([str(binary)],check=True,timeout=30)

if __name__=='__main__':
    main()
