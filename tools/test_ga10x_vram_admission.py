#!/usr/bin/env python3
"""Run production VRAM admission routes against unpublished/quarantined slots.

Extracts the production slot lookup, quarantine rule, grant guard and both
allocation admission routes. Fixtures replace heap facts, BAR1 lookup and the
clear engine; they do not perform GPU or kernel operations.
"""
import argparse
from pathlib import Path
import re
import subprocess
import tempfile
from test_ga10x_firmware_request import extract_item

FIXTURE = r'''
#![allow(dead_code)]
use std::sync::atomic::{AtomicBool, AtomicPtr, AtomicU32, Ordering};
mod gsp_bringup {
    pub const PM_QUARANTINE_NONE: u32 = 0;
    pub const PM_QUARANTINE_BOOT_IN_PROGRESS: u32 = 1;
    pub const PM_QUARANTINE_PERMANENT: u32 = 2;
}
mod ga10x_objects { pub mod clear {
    @PHASE@
    @STATE@
    @STATE_IMPL@
    pub fn state(poisoned: bool) -> State {
        State { phase: if poisoned { POISONED } else { 0 }, stage: 0,
            client_live: false, ring: 0, userd: 0, token: 0, put: 0, seq: 0 }
    }
    pub fn zero(_: &mut crate::Ga10xGpu, _: u64, _: u64) -> Result<(), ()> {
        crate::CLEAR_CALLS.fetch_add(1, crate::Ordering::Relaxed);
        Ok(())
    }
}}
struct Info { heap_base: u64 }
struct Mem { info: Info, client_base: u64, client_last: u64 }
struct Ga10xGpu { mem: Mem, vram_clear: ga10x_objects::clear::State }
static CLEAR_CALLS: AtomicU32 = AtomicU32::new(0);
static BAR_CALLS: AtomicU32 = AtomicU32::new(0);
mod ga10x {
    use super::*;
    @SLOT_CONSTANTS@
    struct Slot { state: AtomicU32, gpu_id: AtomicU32,
        dma_leaked: AtomicBool, gpu: AtomicPtr<Ga10xGpu> }
    static SLOTS: [Slot; 1] = [Slot { state: AtomicU32::new(FREE),
        gpu_id: AtomicU32::new(7), dma_leaked: AtomicBool::new(false),
        gpu: AtomicPtr::new(std::ptr::null_mut()) }];
    @GET@
    @QUARANTINE@
    @DMA@
    @BLOCKED@
    pub fn seed(state: u32, leaked: bool, gpu: *mut Ga10xGpu) {
        SLOTS[0].gpu.store(gpu, Ordering::Relaxed);
        SLOTS[0].dma_leaked.store(leaked, Ordering::Relaxed);
        SLOTS[0].state.store(state, Ordering::Release);
    }
    pub fn active(gpu: *mut Ga10xGpu) { seed(ACTIVE, false, gpu); }
    pub fn quarantine() { seed(QUARANTINED, true, std::ptr::null_mut()); }
    pub fn boot_lost() { seed(BOOTING_SUSPEND_LOST, false, std::ptr::null_mut()); }
    pub fn clean() { seed(FREE, false, std::ptr::null_mut()); }
}
mod gsp_route { use super::*; @ZERO@ }
#[derive(Clone, Copy, Debug, PartialEq, Eq)]
struct NvStatus(u32);
mod status {
    use super::NvStatus;
    pub const OK: NvStatus = NvStatus(0);
    pub const INVALID_STATE: NvStatus = NvStatus(0x40);
}
trait RunlistOwner {}
impl RunlistOwner for () {}
struct Native { status: NvStatus, calls: u32 }
impl Native {
    fn scrub_video_memory(&mut self, _: u32, _: u64, _: u64, _: &dyn RunlistOwner) -> NvStatus {
        self.calls += 1;
        self.status
    }
}
struct LiveEnginePool { native: Option<Native> }
impl LiveEnginePool {
    fn by_gpu_mut(&mut self, _: u32) -> Option<&mut Native> { self.native.as_mut() }
    @SCRUB@
}
#[derive(Clone, Copy)]
struct Video { base: u64, last: u64 }
struct Facts { boot0: u32, video: Option<Video> }
struct Gpus { facts: Facts }
impl Gpus { fn facts_mut(&mut self, _: u32) -> Option<&mut Facts> { Some(&mut self.facts) } }
struct Node { gpus: Gpus }
unsafe fn modeset_bar1_window(_: &mut Node, _: u32) -> Option<(u64,u64)> {
    BAR_CALLS.fetch_add(1, Ordering::Relaxed);
    Some((0x10000000, 0x10000000))
}
@MODESET@
#[test]
fn stale_heap_never_reopens_grants_during_uncertain_dma() {
    let mut node = Node { gpus: Gpus { facts: Facts { boot0: 0x17000000,
        video: Some(Video { base: 0x200000, last: 0xffffff }) } } };
    let mut gpu = Ga10xGpu { mem: Mem { info: Info { heap_base: 0x400000 },
        client_base: 0x600000, client_last: 0xffffff }, vram_clear: ga10x_objects::clear::state(false) };
    // The same stale heap and valid BAR1 remain available throughout this test.
    for mode in 0..3 {
        match mode {
            0 => ga10x::quarantine(),
            1 => ga10x::boot_lost(),
            _ => { gpu.vram_clear = ga10x_objects::clear::state(true); ga10x::active(&mut gpu); }
        }
        assert!(ga10x::vram_grants_blocked(7));
        if mode < 2 { assert!(ga10x::get(7).is_none()); }
        assert_eq!(gsp_route::zero_video(7, 0x200000, 0x1000), Some(false));
        assert_eq!(unsafe { modeset_vram_window(&mut node, 7) }, None);
        assert_eq!(CLEAR_CALLS.load(Ordering::Relaxed), 0);
        assert_eq!(BAR_CALLS.load(Ordering::Relaxed), 0);
        // Device-local quarantine must not reject a healthy sibling's fallback.
        assert!(!ga10x::vram_grants_blocked(8));
        assert_eq!(gsp_route::zero_video(8, 0x200000, 0x1000), None);
    }
    gpu.vram_clear = ga10x_objects::clear::state(false);
    ga10x::active(&mut gpu);
    assert_eq!(gsp_route::zero_video(7, 0x200000, 0x1000), Some(true));
    assert_eq!(unsafe { modeset_vram_window(&mut node, 7) }.unwrap().0, 0x600000);
    assert_eq!(CLEAR_CALLS.load(Ordering::Relaxed), 1);
    let mut pool = LiveEnginePool { native: None };
    assert_eq!(pool.scrub_video_memory(7, 0x200000, 0x1000, &()), status::OK);
    ga10x::clean();
    // A clean teardown leaves stale heap facts but no engine. This used to return OK.
    assert_eq!(pool.scrub_video_memory(7, 0x200000, 0x1000, &()), status::INVALID_STATE);
    pool.native = Some(Native { status: NvStatus(0x55), calls: 0 });
    assert_eq!(pool.scrub_video_memory(7, 0x200000, 0x1000, &()), NvStatus(0x55));
    assert_eq!(pool.native.as_ref().unwrap().calls, 1);
    pool.native.as_mut().unwrap().status = status::OK;
    assert_eq!(pool.scrub_video_memory(7, 0x200000, 0x1000, &()), status::OK);
    ga10x::quarantine();
    assert_eq!(pool.scrub_video_memory(7, 0x200000, 0x1000, &()), NvStatus(0x65));
    assert_eq!(pool.native.as_ref().unwrap().calls, 2);
    ga10x::clean();
    assert!(!ga10x::vram_grants_blocked(7));
    assert_eq!(gsp_route::zero_video(7, 0x200000, 0x1000), None);
    assert_eq!(unsafe { modeset_vram_window(&mut node, 7) }.unwrap().0, 0x200000);
}
'''

def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--rustc', default='rustc')
    args = parser.parse_args()
    root = Path(__file__).resolve().parents[1] / 'src/nvidia/kernel'
    gpu = (root / 'ga10x.rs').read_text()
    clear = (root / 'ga10x_clear.rs').read_text()
    source = FIXTURE
    engine = (root/'rmapi_engine.rs').read_text().split('impl Engine for LiveEnginePool {', 1)[1]
    source = source.replace('@SCRUB@', extract_item(engine, r'^    fn scrub_video_memory\('))
    fields = {'SLOT_CONSTANTS': '\n'.join(re.search(r'^const '+n+r': u32 = .*?;', gpu, re.M).group() for n in ('FREE', 'ACTIVE', 'QUARANTINED', 'BOOTING_SUSPEND_LOST')),
              'PHASE': re.search(r'^const POISONED: u8 = .*?;', clear, re.M).group(),
              'STATE': extract_item(clear, r'^pub\(crate\) struct State\b'),
              'STATE_IMPL': extract_item(clear, r'^impl State\b'),
              'ZERO': extract_item((root/'gsp_route.rs').read_text(), r'^pub\(crate\) fn zero_video\('),
              'MODESET': extract_item((root/'rmapi_node.rs').read_text(), r'^unsafe fn modeset_vram_window\(')}
    for marker, name in [('GET','get'),('QUARANTINE','quarantine_state'),('DMA','dma_quarantined'),('BLOCKED','vram_grants_blocked')]:
        fields[marker] = extract_item(gpu, r'^pub\(crate\) fn '+name+r'\(')
    for marker, code in fields.items():
        source = source.replace('@'+marker+'@', code)
    with tempfile.TemporaryDirectory() as tmp:
        src = Path(tmp)/'vram_admission.rs'; binary = Path(tmp)/'vram_admission_tests'
        src.write_text(source)
        subprocess.run([args.rustc,'--edition=2021','--test','-Dwarnings',str(src),'-o',str(binary)],check=True,timeout=60)
        subprocess.run([str(binary)],check=True,timeout=10)

if __name__ == '__main__':
    main()
