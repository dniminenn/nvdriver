//! Experimental SM86 clear payload for the private GA102/GA106 allocation-clear channel.
//! QMD3 fields follow NVIDIA clc7c0qmd.h at open-gpu-doc 9fdf5c406200.
//! CUDA 580/620 launch captures establish version 3, register rounding and SM
//! partition defaults. Extra instruction/constant invalidation and a system
//! release barrier are deliberate conservative policies, not stock equivalence.
use super::{field, gv100, zero_words};
use core::num::NonZeroU32;

/// Built from tests/hardware/ampere_clear.ptx using ptxas 13.5.37, sm_86.
/// CUDA on the 3060 validated every output byte under both 580 and 620 stacks.
pub const CODE: &[u8; 512] = include_bytes!("clear_sm86.bin");
pub const QMD_WORDS: usize = 64;
pub const CONSTANT_WORDS: usize = 92;
pub const PUSH_WORDS: usize = 77;
pub const THREADS: u32 = 256;
pub const BLOCKS: u32 = 1792;

#[derive(Clone, Copy, Debug, PartialEq, Eq)]
pub enum Error {
    Layout(gv100::Error),
    Size,
    Overlap,
}

#[derive(Clone, Copy, Debug)]
pub struct Validated {
    bindings: gv100::Bindings,
    bytes: u32,
}

/// Caller owns the entire destination, all control pages and the GR channel.
/// Keep code mapped through its trailing prefetch page. Failed completion must
/// retain every mapping and quarantine the destination until proven quiescence.
pub fn validate(bindings: gv100::Bindings, bytes: u32) -> Result<Validated, Error> {
    bindings.validate().map_err(Error::Layout)?;
    if bytes == 0 || bytes > 256 << 20 || bytes & 15 != 0 {
        return Err(Error::Size);
    }
    let end = bindings
        .output
        .checked_add(u64::from(bytes))
        .ok_or(Error::Size)?;
    if end > 1 << 49 {
        return Err(Error::Size);
    }
    if bindings.output < 0x1_0000_0000 && end > 0xfe00_0000 {
        return Err(Error::Overlap);
    }
    for page in [
        bindings.code,
        bindings.constants,
        bindings.qmd,
        bindings.completion,
    ] {
        if page < end && page + 4096 > bindings.output {
            return Err(Error::Overlap);
        }
    }
    Ok(Validated { bindings, bytes })
}

pub fn write_constants(words: &mut [u32; CONSTANT_WORDS], launch: Validated) {
    zero_words(words);
    words[0] = THREADS;
    words[1] = 1;
    words[2] = 1;
    words[3] = BLOCKS;
    words[4] = 1;
    words[5] = 1;
    // Measured by the owned CB0 probe. The shader has no stack references.
    words[0x28 / 4] = 0xfffdc0;
    // c[0][0x118..0x11f] (global descriptor) remains zero, as observed.
    words[0x160 / 4] = launch.bindings.output as u32;
    words[0x164 / 4] = (launch.bindings.output >> 32) as u32;
    words[0x168 / 4] = launch.bytes / 16;
}

pub fn write_qmd(words: &mut [u32; QMD_WORDS], launch: Validated, seq: NonZeroU32) {
    let b = launch.bindings;
    zero_words(words);
    field(words, 128, 6, 63);
    for bit in [134, 186, 187, 188, 189, 190, 191, 378, 382, 640, 819, 823] {
        field(words, bit, 1, 1);
    }
    field(words, 256, 32, (b.code >> 8) as u32);
    field(words, 368, 2, 1);
    field(words, 384, 32, BLOCKS);
    field(words, 416, 16, 1);
    field(words, 448, 16, 1);
    field(words, 544, 18, 0x400);
    field(words, 562, 6, 3);
    field(words, 569, 6, 26);
    field(words, 580, 4, 3);
    field(words, 592, 16, THREADS);
    field(words, 608, 16, 1);
    field(words, 624, 16, 1);
    field(words, 648, 9, 16); // compiled 10 registers, CUDA rounds to 16
    field(words, 657, 6, 3);
    field(words, 763, 5, 1);
    field(words, 768, 32, b.completion as u32);
    field(words, 800, 8, (b.completion >> 32) as u32);
    field(words, 830, 2, 1);
    field(words, 832, 32, seq.get());
    field(words, 1024, 32, b.constants as u32);
    field(words, 1056, 17, (b.constants >> 32) as u32);
    field(words, 1074, 1, 1);
    field(words, 1075, 13, (CONSTANT_WORDS * 4 / 16) as u32);
    field(words, 1536, 32, b.code as u32);
    field(words, 1568, 17, (b.code >> 32) as u32);
    field(words, 1632, 9, (b.code >> 40) as u32);
    field(words, 1641, 9, 2);
    field(words, 1656, 8, 0x86);
}

pub fn write_pushbuffer(
    words: &mut [u32; PUSH_WORDS],
    launch: Validated,
    seq: NonZeroU32,
) -> Result<(), crate::channels::EncodeError> {
    use crate::channels::{method_header, MethodMode};
    // cla06fsubch.h: COMPUTE=1, 3D=0. A syntactically valid method on
    // subchannel 0 faults with a GR class/subchannel mismatch on GA106.
    super::write_setup(words, 0xc7c0, 1)?;
    // Original CUDA 580 GA106 capture: SET_SPA_VERSION 8.6, then an inline
    // QMD at 0x318 (two shifted-address words followed by 64 descriptor words).
    // libcuda .text+0x17fec8 emits header 0x204220c6 and copies 0x100 bytes.
    words[8] = method_header(MethodMode::Increment, 0x310, 1, 1)?;
    words[9] = 0x806;
    words[10] = method_header(MethodMode::Increment, 0x318, 1, 66)?;
    words[11] = (launch.bindings.qmd >> 40) as u32;
    words[12] = (launch.bindings.qmd >> 8) as u32;
    let qmd: &mut [u32; QMD_WORDS] = (&mut words[13..]).try_into().unwrap();
    write_qmd(qmd, launch, seq);
    Ok(())
}
