//! Video-memory PTEs of compressible kinds on GA10x: page granularity and the comptagline field.
//!
//! `dmaUpdateVASpace_GM107` never maps a compressible surface with 4 KiB pages, and
//! `kgmmuFieldSetKindCompTags_IMPL` fills `NV_MMU_VER2_PTE_COMPTAGLINE` by the memory system's mode:
//! 1 in raw mode, `memmgrDetermineComptag_TU102` (1 + SPA 35:16) in one-to-one mode.

use crate::rmapi::memory::is_turing_compressible_kind;
use crate::rmapi::status;
use nv_rs_abi::NvStatus;

pub const PAGE_64K: u64 = 0x1_0000;
/// `NV_MMU_VER2_PTE_COMPTAGLINE` is bits 55:36.
const COMPTAG_SHIFT: u32 = 36;
const COMPTAG_MASK: u64 = 0xf_ffff;
/// `NV_MMU_VER2_PTE_COMPTAGLINE` plus the address field, the part of a video PTE a rewrite recomputes.
pub const PTE_ADDR_COMPTAG_MASK: u64 = 0x00ff_ffff_ffff_ff00;

/// The one-to-one mode comptagline field of the page at `pa`; zero for an uncompressed `kind`.
pub const fn comptag_field(kind: u8, pa: u64) -> u64 {
    comptag_field_mode(kind, pa, false)
}

/// `kgmmuFieldSetKindCompTags_IMPL`: in raw mode (`bUseRawModeComptaglineAllocation`) the hardware
/// keeps the tags and every compressible PTE carries comptagline 1.
pub const fn comptag_field_mode(kind: u8, pa: u64, raw: bool) -> u64 {
    if !is_turing_compressible_kind(kind) {
        return 0;
    }
    if raw {
        return 1 << COMPTAG_SHIFT;
    }
    ((1 + ((pa >> 16) & COMPTAG_MASK)) & COMPTAG_MASK) << COMPTAG_SHIFT
}

/// The page address of a valid video-memory PTE (`NV_MMU_VER2_PTE_ADDRESS_VID`, bits 32:8).
pub const fn vram_pte_addr(entry: u64) -> u64 {
    ((entry >> 8) & 0x1ff_ffff) << 12
}

/// The PTE of a video-memory page at `pa`: valid, video aperture, `kind`, and the comptagline of
/// a compressible kind.
pub const fn vram_pte(pa: u64, kind: u8, read_only: bool, volatile: bool) -> u64 {
    let mut pte = (pa >> 4) | 1 | (kind as u64) << 56 | comptag_field(kind, pa);
    if volatile {
        pte |= 1 << 3;
    }
    if read_only {
        pte |= 1 << 6;
    }
    pte
}

/// A mapping or unmapping of a compressible surface must start and end on 64 KiB boundaries in the
/// VA space and in memory.
pub const fn check_span(va: u64, pa: u64, len: u64) -> NvStatus {
    if (va | pa | len) & (PAGE_64K - 1) != 0 {
        status::INVALID_ARGUMENT
    } else {
        status::OK
    }
}

#[cfg(test)]
#[path = "compr_pte_tests.rs"]
mod tests;
