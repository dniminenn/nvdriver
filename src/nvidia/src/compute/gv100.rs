//! Native sm70 acceptance payload using NVIDIA's published QMD2.2 schema.
//! The fixed shader is compiled from tests/hardware/native_hello.cu. Its real
//! original-driver baseline validates the shader, not this submission path.
//! Callers retain all five mappings, an initialized GR context, FIFO and TSG
//! ownership through completion or proven hardware quiescence on failure.
use super::{field, zero_words};
use crate::channels::EncodeError;
use core::num::NonZeroU32;

pub const CODE: &[u8; 256] = include_bytes!("native_hello_sm70.bin");
pub const QMD_WORDS: usize = 64;
pub const CONSTANT_WORDS: usize = 92;
pub const PUSH_WORDS: usize = 12;
pub const OUTPUT_WORDS: usize = 64;

#[derive(Clone, Copy, Debug, PartialEq, Eq)]
pub struct Bindings {
    pub code: u64,
    pub constants: u64,
    pub output: u64,
    pub qmd: u64,
    pub completion: u64,
}
#[derive(Clone, Copy, Debug, PartialEq, Eq)]
pub enum Error {
    Alignment,
    AddressWidth,
    AliasedPages,
    ShaderWindow,
}
/// Only layout validation; this value grants no memory or GPU capability.
#[derive(Clone, Copy, Debug)]
pub struct Validated(Bindings);
impl Bindings {
    /// This smoke route uses five distinct4K pages. QMD signaling and its
    /// one-word release have40-bit addresses; code/CB0/output use49-bit VAs.
    pub fn validate(self) -> Result<Validated, Error> {
        let pages = [
            self.code,
            self.constants,
            self.output,
            self.qmd,
            self.completion,
        ];
        for (index, &page) in pages.iter().enumerate() {
            if page == 0 || page & 4095 != 0 {
                return Err(Error::Alignment);
            }
            if page >= 1 << 49 {
                return Err(Error::AddressWidth);
            }
            if (0xfe00_0000..0x1_0000_0000).contains(&page) {
                return Err(Error::ShaderWindow);
            }
            if pages[..index].contains(&page) {
                return Err(Error::AliasedPages);
            }
        }
        if self.qmd >= 1 << 40 || self.completion >= 1 << 40 {
            return Err(Error::AddressWidth);
        }
        Ok(Validated(self))
    }
}

/// The descriptor requests instruction/constant/data cache invalidation and
/// a system-memory-barrier release for CPU polling. Those are explicit smoke
/// policies, not a claim of identical original CUDA scheduling/performance.
/// Shared-memory config3/25/3 follows Mesa's GV1008K/96K/8K size encoding for
/// a zero-shared-memory shader; this smoke policy still needs hardware proof.
pub fn write_qmd(words: &mut [u32; QMD_WORDS], binding: Validated, payload: NonZeroU32) {
    let b = binding.0;
    zero_words(words);
    for bit in [134, 138, 186, 187, 188, 189, 190, 191, 366, 378] {
        field(words, bit, 1, 1);
    }
    field(words, 368, 2, 1); // CWD L1_SYSMEMBAR
    field(words, 384, 32, 1); // grid1x1x1
    field(words, 416, 16, 1);
    field(words, 448, 16, 1);
    field(words, 562, 7, 3);
    field(words, 569, 7, 25);
    field(words, 576, 4, 2);
    field(words, 580, 4, 2);
    field(words, 592, 16, OUTPUT_WORDS as u32);
    field(words, 608, 16, 1);
    field(words, 624, 16, 1);
    field(words, 640, 1, 1); // CB0 valid
    field(words, 648, 9, 8); // actual compiled shader register count
    field(words, 657, 7, 3);
    field(words, 736, 32, b.completion as u32);
    field(words, 768, 8, (b.completion >> 32) as u32);
    field(words, 799, 1, 1); // one-word semaphore, not four-word timestamp
    field(words, 800, 32, payload.get());
    field(words, 1024, 32, b.constants as u32);
    field(words, 1056, 17, (b.constants >> 32) as u32);
    field(words, 1074, 1, 1); // invalidate CB0
    field(words, 1075, 13, (CONSTANT_WORDS * 4 / 16) as u32);
    field(words, 1536, 32, b.code as u32);
    field(words, 1568, 17, (b.code >> 32) as u32);
}

/// Initialize precisely the constants used by this compiled shader, including
/// its CUDA ABI parameter offsets160/168/16c. The zero stack base at28 is not
/// dereferenced: cuobjdump confirms STACK/LOCAL/SHARED all zero.
pub fn write_constants(words: &mut [u32; CONSTANT_WORDS], binding: Validated, seed: u32) {
    zero_words(words);
    words[0] = OUTPUT_WORDS as u32;
    words[1] = 1;
    words[2] = 1;
    words[0x160 / 4] = binding.0.output as u32;
    words[0x164 / 4] = (binding.0.output >> 32) as u32;
    words[0x168 / 4] = seed;
    words[0x16c / 4] = OUTPUT_WORDS as u32;
}

/// Emit the class/window/PCAS methods. The enclosing initialized channel owns
/// engine binding, GR context, local-memory policy and any additional required
/// initial methods. This packet alone is not a complete channel bootstrap.
pub fn write_pushbuffer(
    words: &mut [u32; PUSH_WORDS],
    binding: Validated,
    subchannel: u8,
) -> Result<(), EncodeError> {
    super::write_pushbuffer(words, binding.0.qmd, 0xc3c0, subchannel)
}
pub const fn expected_output(seed: u32, index: u32) -> u32 {
    seed ^ index.wrapping_mul(0x9e37_79b9)
}
