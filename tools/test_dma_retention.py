#!/usr/bin/env python3
"""Link production DMA ledger/FFI with extracted C abandonment and alias admission."""
import argparse
from pathlib import Path
import subprocess
import tempfile
from test_ga10x_firmware_request import extract_item

RUST = r'''
#![allow(dead_code)]
use core::{ffi::c_void,ptr};
#[path="@LEDGER@"] mod ledger;
use ledger::{DmaMapLedger,DmaMapRecord};
struct Slots([Option<DmaMapRecord>;16]);
impl Slots {fn as_slice(&self)->&[Option<DmaMapRecord>]{&self.0}
 fn as_mut_slice(&mut self)->&mut[Option<DmaMapRecord>]{&mut self.0}
 fn len(&self)->usize{16}}
static mut DMA_MAP_SLOTS:Slots=Slots([None;16]);
static mut DMA_MAP_COUNT:usize=0;
static mut DMA_MAP_NEEDS_SYNC_COUNT:usize=0;
@FFI@
#[unsafe(no_mangle)]
pub unsafe extern "C" fn seed(a:*mut c_void,dm:*mut c_void,sync:bool) {
 let slots=unsafe{&mut *ptr::addr_of_mut!(DMA_MAP_SLOTS)};
 assert!(DmaMapLedger::insert_with_sync(slots.as_mut_slice(),a as usize,0,1,dm as usize,sync).is_ok());
 unsafe {DMA_MAP_COUNT+=1;DMA_MAP_NEEDS_SYNC_COUNT+=usize::from(sync);}
}
#[unsafe(no_mangle)]
pub unsafe extern "C" fn map_count()->usize {unsafe {DMA_MAP_COUNT}}
'''
C = r'''
#include <stdbool.h>
#include <stdint.h>
#include <stddef.h>
#include <assert.h>
typedef uint64_t u64; typedef uint32_t u32;
#define NV_RS_STATUS_NOT_SUPPORTED 0x56
#define NV_RS_STATUS_NO_MEMORY 0x51
struct nv_rs_rmapi_alloc {u64 token,pfn;};
typedef u64 dma_addr_t;
#define U64_MAX UINT64_MAX
#define PAGE_SHIFT 12
#define PAGE_SIZE 4096ULL
#define PAGE_MASK (~(PAGE_SIZE-1))
enum dma_data_direction { DMA_BIDIRECTIONAL };
struct scatterlist {u64 address,length;};
struct sg_table {struct scatterlist *sg;unsigned int count;};
#define for_each_sgtable_dma_sg(t,s,i) for(i=0;i<(t)->count && ((s)=&(t)->sg[i],true);i++)
#define sg_dma_len(s) ((s)->length)
#define sg_dma_address(s) ((s)->address)
struct nv_rs_rmapi_dma_map {bool needs_sync,sg_mapped,contiguous,coherent,abandoned;u64 map_bytes,mapped_pages_count,count,encoded[1];u32 gpu_id;void *dev;struct sg_table sgt;};
static int cpu_syncs,dev_syncs;
static void dma_sync_single_for_cpu(void*d,dma_addr_t a,size_t n,enum dma_data_direction dir){cpu_syncs++;}
static void dma_sync_single_for_device(void*d,dma_addr_t a,size_t n,enum dma_data_direction dir){dev_syncs++;}
@SYNC_CTX@
@SYNC@
@ABANDON_MAP@
struct nv_rs_dma_peer {struct nv_rs_rmapi_alloc *alloc;struct nv_rs_rmapi_dma_map *dm;};
struct nv_rs_dma_peer_set {bool walk_ledger;size_t count;struct nv_rs_dma_peer *peers;};
extern void seed(void*,void*,bool);
extern void nv_rs_dma_reg_for_each_alloc(void*,void (*cb)(void*,void*),void*);
extern size_t map_count(void);
extern size_t nv_rs_dma_reg_retain_for_alloc(void*);
extern bool nv_rs_dma_reg_has_any_needs_sync(void);
extern bool nv_rs_dma_reg_can_admit(void*,void*,bool);
extern size_t nv_rs_dma_reg_slot_len(void);
extern bool nv_rs_dma_reg_entry_at(size_t,void**,void**,void**,bool*);
extern void *nv_rs_dma_reg_pop_for_alloc(void*);
extern void *nv_rs_dma_reg_pop_for_dev(void*);
static struct nv_rs_rmapi_alloc source={1,42},second={4,43};
static int nv_rs_rmapi_alloc_lock,lock_depth,module_pins;
static bool nv_rs_rmapi_abandon_pinned;
#define THIS_MODULE ((void*)1)
static void __module_get(void *m){assert(m==THIS_MODULE);module_pins++;}
static void mutex_lock(int *m){(void)m;assert(lock_depth++==0);}
static void mutex_unlock(int *m){(void)m;assert(--lock_depth==0);}
static void pr_warn(const char *fmt,...){(void)fmt;}
static void *nv_rs_alloc_reg_abandon(u64 token){
 assert(lock_depth==1);if(token && source.token==token){source.token=0;return &source;}if(token && second.token==token){second.token=0;return &second;}return NULL;
}
static int nv_rs_rmapi_has_atomic_pin_locked(struct nv_rs_rmapi_alloc*a,u64 s,u64 n){return 0;}
static int nv_rs_rmapi_dma_map_has_atomic_pin_locked(struct nv_rs_rmapi_alloc*a,struct nv_rs_rmapi_dma_map*d){return 0;}
static int nv_rs_rmapi_candidate_has_dup_pfns_locked(struct nv_rs_rmapi_alloc*a,struct nv_rs_rmapi_dma_map*d,bool e,u64 s,u64 n,size_t*b){return 0;}
static bool nv_rs_dma_peer_set_collect_locked(struct nv_rs_dma_peer_set*s,struct nv_rs_rmapi_dma_map*d,bool c){return false;}
static bool nv_rs_dma_scan_step(size_t*b){return true;}
static int nv_rs_rmapi_range_overlaps_dma_map_checked(struct nv_rs_rmapi_alloc*a,u64 s,u64 n,void*o,void*d,size_t*b){return a->pfn==((struct nv_rs_rmapi_alloc*)o)->pfn;}
static int nv_rs_rmapi_dma_map_overlaps_dma_map(struct nv_rs_rmapi_alloc*a,struct nv_rs_rmapi_dma_map*d,void*o,void*p){return a->pfn==((struct nv_rs_rmapi_alloc*)o)->pfn;}
@ABANDON@
@ADMIT@
int main(int argc,char**argv){
 (void)argv;bool bounced=argc==1;
 struct nv_rs_rmapi_dma_map dm={.needs_sync=bounced,.map_bytes=4096,.count=1,.encoded={4097}};
 struct nv_rs_dma_sync_ctx ctx={.length=4096};
 nv_rs_dma_sync_range(&dm,&ctx,false);nv_rs_dma_sync_range(&dm,&ctx,true);
 assert(cpu_syncs==1 && dev_syncs==1);
 struct nv_rs_rmapi_alloc alias={2,42},unrelated={3,99};size_t budget=100;
 seed(&source,&dm,bounced);
 nv_rs_rmapi_os_abandon_pages(99);assert(module_pins==0);
 nv_rs_rmapi_os_abandon_pages(1);assert(module_pins==1);assert(dm.abandoned);
 nv_rs_dma_sync_range(&dm,&ctx,false);nv_rs_dma_sync_range(&dm,&ctx,true);
 assert(cpu_syncs==1 && dev_syncs==1);
 nv_rs_rmapi_os_abandon_pages(1);assert(module_pins==1);
 assert(map_count()==1);assert(nv_rs_dma_reg_has_any_needs_sync()==bounced);
 assert(nv_rs_dma_reg_pop_for_alloc(&source)==NULL);
 assert(nv_rs_dma_reg_pop_for_dev((void*)1)==NULL);
 assert(map_count()==1);
 assert(nv_rs_rmapi_dma_can_admit_range_peers_locked(&alias,NULL,0,1,true,NULL,&budget)==NV_RS_STATUS_NOT_SUPPORTED);
 assert(nv_rs_rmapi_dma_can_admit_range_peers_locked(&alias,NULL,0,1,false,NULL,&budget)==(bounced?NV_RS_STATUS_NOT_SUPPORTED:0));
 assert(nv_rs_rmapi_dma_can_admit_range_peers_locked(&unrelated,NULL,0,1,true,NULL,&budget)==0);
 // A second distinct abandonment retains the one permanent module reference.
 struct nv_rs_rmapi_dma_map dm2={0};seed(&second,&dm2,false);
 nv_rs_rmapi_os_abandon_pages(4);assert(module_pins==1 && dm2.abandoned);
 assert(map_count()==2);return 0;
}
'''

def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--rustc", default="rustc")
    args = parser.parse_args()
    root = Path(__file__).resolve().parents[1]
    kernel = (root / "src/nvidia/kernel/rmapi_memory.rs").read_text()
    names = [
        "nv_rs_dma_reg_retain_for_alloc",
        "nv_rs_dma_reg_has_any_needs_sync",
        "nv_rs_dma_reg_can_admit",
        "nv_rs_dma_reg_slot_len",
        "nv_rs_dma_reg_entry_at",
        "nv_rs_dma_reg_pop_for_alloc",
        "nv_rs_dma_reg_pop_for_dev",
        "nv_rs_dma_reg_for_each_alloc",
    ]
    ffi = "\n".join(
        '#[unsafe(no_mangle)]\n'
        + extract_item(kernel, rf'^pub unsafe extern "C" fn {name}\(')
        for name in names
    )
    ffi += "\n" + extract_item(kernel, r"^fn retire_dma_record\(")
    source = (root / "kernel-open/nvidia/rmapi_node.c").read_text()
    items = {
        "@ABANDON@": [
            r"^static void nv_rs_rmapi_abandon_pages_locked\(u64 token\)\n",
            r"^void nv_rs_rmapi_os_abandon_pages\(u64 token\)\n",
        ],
        "@ADMIT@": [r"^static u32 nv_rs_rmapi_dma_can_admit_range_peers_locked\("],
        "@SYNC@": [r"^static void nv_rs_dma_sync_range\("],
        "@ABANDON_MAP@": [r"^static void nv_rs_dma_abandon_map\("],
    }
    body = C
    for marker, patterns in items.items():
        body = body.replace(marker, "\n".join(extract_item(source, p) for p in patterns))
    body = body.replace(
        "@SYNC_CTX@", extract_item(source, r"^struct nv_rs_dma_sync_ctx (?=\{)") + ";"
    )
    with tempfile.TemporaryDirectory() as tmp:
        directory = Path(tmp)
        rust = directory / "ledger.rs"
        c = directory / "retention.c"
        library = directory / "libledger.a"
        executable = directory / "retention"
        rust.write_text(
            RUST.replace("@LEDGER@", str(root / "src/nvidia/src/rmapi/alloc_registry.rs"))
            .replace("@FFI@", ffi)
        )
        c.write_text(body)
        subprocess.run(
            [args.rustc, "--edition=2021", "--crate-type=staticlib", "-Dwarnings",
             str(rust), "-o", str(library)],
            check=True, timeout=90,
        )
        subprocess.run(
            ["cc", "-std=c11", "-Wall", "-Wextra", "-Werror", "-Wno-unused-parameter",
             str(c), str(library), "-ldl", "-lpthread", "-lm", "-o", str(executable)],
            check=True, timeout=60,
        )
        for arguments in ([], ["coherent"]):
            subprocess.run([str(executable), *arguments], check=True, timeout=10)
    print("PASS retained DMA alias checks, cleanup exclusion, sync guard, counters and module pin")


if __name__ == "__main__":
    main()
