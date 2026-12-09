//! Retiring GPU L2 lines of system memory on Ampere (`kmemsysCacheOp_GM200` with
//! FB_CACHE_SYSTEM_MEMORY: INVALIDATE is promoted to EVICT, `_nv041575rm`), each register
//! written 1 and polled until its PENDING and OUTSTANDING bits clear (`kmemsysDoCacheOp_GM107`,
//! `_nv041588rm`). The sysmem invalidate goes through the virtual-function register window
//! (`_nv041704rm`: `virtualRegPhysOffset + 0xf00`, 0xb8_0000 on a physical function).

use crate::rmapi::memory::OsMemory;
use nv_rs_abi::NvStatus;

/// `NV_UFLUSH_L2_FLUSH_DIRTY`.
pub const L2_FLUSH_DIRTY: u32 = 0x7_0010;
/// `NV_VIRTUAL_FUNCTION_FULL_PHYS_OFFSET` base + `NV_VIRTUAL_FUNCTION_PRIV_L2_SYSMEM_INVALIDATE`.
pub const VF_L2_SYSMEM_INVALIDATE: u32 = 0xb8_0000 + 0xf00;
/// PENDING (bit 0) and OUTSTANDING (bit 1) of every `NV_UFLUSH_*` operation register.
pub const BUSY_MASK: u32 = 3;

#[derive(Clone, Copy, Debug, PartialEq, Eq)]
pub enum FlushError {
    /// The pre-flush (`kbusSendSysmembar`) did not complete.
    Sysmembar,
    /// The register stayed busy past the deadline.
    Timeout(u32),
    /// The register read all ones or a PRI error: completion cannot be established.
    Lost(u32),
}

pub trait UflushIo {
    /// `kbusSendSysmembar`, issued before the cache operations.
    fn sysmembar(&mut self) -> Result<(), FlushError>;
    fn read(&mut self, reg: u32) -> u32;
    fn write(&mut self, reg: u32, value: u32);
    /// Starts the deadline of the whole sequence (`gpuSetTimeout` with the default timeout).
    fn start_deadline(&mut self);
    /// Whether that deadline has passed; may pause between polls.
    fn expired(&mut self) -> bool;
}

/// As `_nv041588rm`: once the deadline passed, the register gets one more read before the timeout.
fn issue(io: &mut impl UflushIo, reg: u32) -> Result<(), FlushError> {
    io.write(reg, 1);
    let mut expired = false;
    loop {
        let value = io.read(reg);
        if crate::gpu::gr_golden::is_pri_error(value) {
            return Err(FlushError::Lost(reg));
        }
        if value & BUSY_MASK == 0 {
            return Ok(());
        }
        if expired {
            return Err(FlushError::Timeout(reg));
        }
        expired = io.expired();
    }
}

/// Writes back dirty L2 lines and invalidates the clean system-memory lines, both under the one
/// timeout `_nv041575rm` arms after the sysmembar. Stricter than the original, which ignores the
/// sysmembar's status, keeps going past a failed dirty flush, and reports success for a GPU it
/// marked lost: any failure, including all-ones or PRI-error reads, fails retirement, so pages are kept.
pub fn evict_sysmem(io: &mut impl UflushIo) -> Result<(), FlushError> {
    io.sysmembar()?;
    io.start_deadline();
    issue(io, L2_FLUSH_DIRTY)?;
    issue(io, VF_L2_SYSMEM_INVALIDATE)
}

/// GPU-cached system memory mapped through a UVM page tree: GPU VA `[start, end)` of allocation `token`. The tree holds
/// one reference on each token it has records of (`track_map`), dropped only once a retirement confirmed that no L2 line
/// of the pages is left (`finish_unmap`): stock's `DupMemory` reference, released after `uvm_ext_gpu_map_destroy`'s
/// L2 invalidate.
#[derive(Clone, Copy, Debug, PartialEq, Eq)]
pub struct CachedMap {
    pub start: u64,
    pub end: u64,
    pub token: u64,
}

impl CachedMap {
    fn overlaps(&self, base: u64, end: u64) -> bool {
        self.start < end && base < self.end
    }
}

/// A page tree's records ([`CachedMap`]), in any order.
pub trait CachedMaps {
    fn maps(&self) -> &[CachedMap];
    fn set(&mut self, index: usize, map: CachedMap);
    /// Removes record `index`; the others may change places.
    fn remove(&mut self, index: usize);
    /// False when there is no room.
    fn push(&mut self, map: CachedMap) -> bool;
}

/// What a retirement needs of the operating system.
pub trait RetireOs {
    /// Retires the L2 lines of system memory of `gpu`; an error leaves some possibly in it.
    fn retire(&mut self, gpu: u32) -> Result<(), NvStatus>;
    /// Takes a reference on a live allocation.
    fn retain(&mut self, token: u64) -> bool;
    fn release(&mut self, token: u64);
    /// Leaves the allocation's pages allocated and mapped until reboot.
    fn abandon(&mut self, gpu: u32, token: u64);
}

impl<T: OsMemory + ?Sized> RetireOs for T {
    fn retire(&mut self, gpu: u32) -> Result<(), NvStatus> {
        self.flush_gpu_cache(gpu)
    }
    fn retain(&mut self, token: u64) -> bool {
        self.retain_shared_pages(token) == NvStatus::OK
    }
    fn release(&mut self, token: u64) {
        self.release_shared_pages(token);
    }
    fn abandon(&mut self, gpu: u32, token: u64) {
        self.abandon_pages(gpu, token);
    }
}

/// Before writing cached PTEs for `map`: true when the tree holds `map.token` and has the record, so the PTEs may be
/// cached; false when they must be volatile (no reference could be taken, or no room for the record).
pub fn track_map(maps: &mut impl CachedMaps, os: &mut impl RetireOs, map: CachedMap) -> bool {
    let held = maps.maps().iter().any(|m| m.token == map.token);
    if !held && !os.retain(map.token) {
        return false;
    }
    if maps.push(map) {
        return true;
    }
    if !held {
        os.release(map.token);
    }
    false
}

/// Before the PTEs of `[base, end)` are cleared: a range with cached system memory makes the tree's retirement pending,
/// and it stays so until a retirement succeeds, whatever the PTEs say by then.
pub fn begin_unmap(maps: &impl CachedMaps, pending: &mut bool, base: u64, end: u64) {
    if maps.maps().iter().any(|m| m.overlaps(base, end)) {
        *pending = true;
    }
}

/// After the PTEs of `[base, end)` are cleared; `invalidated` is the TLB invalidate that followed. A pending retirement
/// runs only after a confirmed invalidate (a stale translation could refill the L2 afterwards); once it succeeded the
/// records lose the range and a token without records is released. When either fails, every allocation the range
/// mapped is abandoned, the retirement stays pending for the next unmap, and the error is returned: the caller keeps
/// the tree and the VA range.
pub fn finish_unmap(
    maps: &mut impl CachedMaps,
    pending: &mut bool,
    os: &mut impl RetireOs,
    gpu: u32,
    (base, end): (u64, u64),
    invalidated: Result<(), NvStatus>,
) -> Result<(), NvStatus> {
    if !*pending {
        return Ok(());
    }
    if let Err(error) = invalidated.and_then(|()| os.retire(gpu)) {
        let mut index = 0;
        while let Some(&map) = maps.maps().get(index) {
            if !map.overlaps(base, end) {
                index += 1;
                continue;
            }
            os.abandon(gpu, map.token);
            let mut other = 0;
            while let Some(m) = maps.maps().get(other) {
                if m.token == map.token {
                    maps.remove(other);
                } else {
                    other += 1;
                }
            }
            index = 0;
        }
        return Err(error);
    }
    *pending = false;
    let mut index = 0;
    while let Some(&map) = maps.maps().get(index) {
        if !map.overlaps(base, end) {
            index += 1;
            continue;
        }
        let (head, tail) = (map.start < base, map.end > end);
        if head && tail {
            // without room for the tail the record stays whole: its token is kept the longer
            if maps.push(CachedMap { start: end, ..map }) {
                maps.set(index, CachedMap { end: base, ..map });
            }
        } else if head {
            maps.set(index, CachedMap { end: base, ..map });
        } else if tail {
            maps.set(index, CachedMap { start: end, ..map });
        } else {
            maps.remove(index);
            if !maps.maps().iter().any(|m| m.token == map.token) {
                os.release(map.token);
            }
            continue;
        }
        index += 1;
    }
    Ok(())
}

#[cfg(test)]
#[path = "uflush_tests.rs"]
mod tests;
