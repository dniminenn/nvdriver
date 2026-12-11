//! Retiring GPU L2 lines of system memory on Ampere (`kmemsysCacheOp_GM200` with
//! FB_CACHE_SYSTEM_MEMORY: INVALIDATE is promoted to EVICT, `_nv041575rm`), each register
//! written 1 and polled until its PENDING and OUTSTANDING bits clear (`kmemsysDoCacheOp_GM107`,
//! `_nv041588rm`). The sysmem invalidate goes through the virtual-function register window
//! (`_nv041704rm`: `virtualRegPhysOffset + 0xf00`, 0xb8_0000 on a physical function).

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

#[cfg(test)]
#[path = "uflush_tests.rs"]
mod tests;
