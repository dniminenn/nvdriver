//! Hardware compute payloads. Encoding a descriptor does not initialize GR,
//! publish a channel, establish mappings, or prove execution.
pub mod ampere_clear;
pub mod gv100;

use crate::channels::{method_header, EncodeError, MethodMode};

// Shared word initialization from the GV100 encoder. The byte-slice zero
// helper cannot accept u32 words without an unsafe cast (forbidden in core).
// Keep the compiler barrier so kernel code never gains a memset call.
fn zero_words(words: &mut [u32]) {
    for word in words.iter_mut() {
        *word = core::hint::black_box(0);
    }
}

fn field<const N: usize>(words: &mut [u32; N], low: u16, width: u8, value: u32) {
    let index = usize::from(low / 32);
    let shift = u32::from(low % 32);
    let mask = u32::MAX >> (32 - u32::from(width));
    debug_assert!(shift + u32::from(width) <= 32 && value & !mask == 0);
    words[index] = (words[index] & !(mask << shift)) | (value << shift);
}

fn write_pushbuffer(
    words: &mut [u32; 12],
    qmd: u64,
    class: u32,
    subchannel: u8,
) -> Result<(), EncodeError> {
    write_setup(words, class, subchannel)?;
    let qmd_header = method_header(MethodMode::Increment, 0x2b4, subchannel, 1)?;
    let signal = method_header(MethodMode::Increment, 0x2bc, subchannel, 1)?;
    words[8] = qmd_header;
    words[9] = (qmd >> 8) as u32;
    words[10] = signal;
    words[11] = 3; // invalidate + schedule
    Ok(())
}

// Common object/window setup; the callers own arrays with at least eight words.
fn write_setup(words: &mut [u32], class: u32, subchannel: u8) -> Result<(), EncodeError> {
    let object = method_header(MethodMode::Increment, 0, subchannel, 1)?;
    let shared = method_header(MethodMode::Increment, 0x2a0, subchannel, 2)?;
    let local = method_header(MethodMode::Increment, 0x7b0, subchannel, 2)?;
    words[0] = object;
    words[1] = class;
    words[2] = shared;
    words[3] = 0;
    words[4] = 0xfe00_0000;
    words[5] = local;
    words[6] = 0;
    words[7] = 0xff00_0000;
    Ok(())
}
