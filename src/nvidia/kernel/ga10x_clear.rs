//! Synchronous GA102/GA106 compute clearing; callers hold the node lock.
//! Uses the checked SM86 payload and shared golden-channel GR bootstrap.
//! All private channel backing stays until proven GSP shutdown, including
//! partial setup. Every clear completes before the allocation is granted.
use super::{channel_submit_token, golden, gr_bootstrap, GrBootstrap};
use crate::ga10x::Ga10xGpu;
use crate::ga10x_gsp::{self, EINVAL, EIO, ENOMEM, EREMOTEIO};
use core::num::NonZeroU32;
use nv_rs_core::compute::{ampere_clear as compute, gv100::Bindings};
use nv_rs_core::gpu::{ga10x_gsp as fw, gv100_ce_scrub as ce};

const CLIENT: u32 = 0xc1e0_f003;
const DEVICE: u32 = 0xcaf0_0000;
const SUBDEV: u32 = 0xcaf0_0001;
const GROUP: u32 = 0xcaf0_0002;
const VAS: u32 = 0xbaba_0042;
const CHANNEL: u32 = 0xbaba_0045;
const COMPUTE: u32 = 0xbaba_0046;
// Normal channels start at 8; the transient golden channel uses 1.
const CHID: u32 = 3;
const ENGINE: u32 = 1; // NV2080_ENGINE_TYPE_GR0
const CLASS: u32 = 0xc7c0;
const RING_VA: u64 = 0x1_2000_0000;
const RING_BYTES: u64 = 0xe000;
const FB_VA: u64 = 0x10_0000_0000;
const FB_COMPR_VA: u64 = 0x80_0000_0000;
const QMD: u64 = 0xa000;
const CONSTANTS: u64 = 0xb000;
const CODE: u64 = 0xc000;
const GPFIFO: u64 = 0x8000;
const COMPLETION: u64 = 0x9000;
const HOST: u64 = 0x9004;
const UNAVAILABLE: u8 = 1;
const READY: u8 = 2;
const POISONED: u8 = 3;

/// Zero is cold. Partial setup is retained, never recycled beneath GSP.
/// VRAM belongs to the GPU lifetime pool; SysPool closes after firmware stops.
pub(crate) struct State {
    phase: u8,
    stage: u32,
    client_live: bool,
    ring: u64,
    userd: u64,
    token: u32,
    put: u32,
    seq: u32,
}

impl State {
    pub(crate) fn poisoned(&self) -> bool {
        self.phase == POISONED
    }
}

fn status(pci: *mut core::ffi::c_void, st: u32) -> Result<(), i32> {
    if st == 0 {
        Ok(())
    } else {
        ga10x_gsp::error(
            pci,
            b"compute clear: RM refusal (status)\0",
            u64::from(st),
            0,
            0,
            0,
        );
        Err(EIO)
    }
}

#[inline(never)]
fn setup(g: &mut Ga10xGpu) -> Result<(), i32> {
    g.vram_clear.phase = UNAVAILABLE;
    g.vram_clear.stage = 1;
    g.vram_clear.token = channel_submit_token(g, ENGINE, CHID).ok_or(EINVAL)?;
    g.vram_clear.ring = g.mem.alloc(RING_BYTES, 0x1000).ok_or(ENOMEM)?;
    g.vram_clear.userd = g.mem.alloc(0x1000, 0x1000).ok_or(ENOMEM)?;
    let inst = g.mem.alloc(0x1000, 0x1000).ok_or(ENOMEM)?;
    // Finish the original golden-context lifecycle first. Its buffers are
    // independent of this persistent private context and its QMD storage.
    golden(g)?;
    let ctx = g.ctx_sizes();
    let main = g.mem.alloc(ctx[0], 0x1000).ok_or(ENOMEM)?;
    let patch = g.mem.alloc(ctx[2], 0x1000).ok_or(ENOMEM)?;
    let mut pb = crate::ga10x_mem::params(4)?;
    let p = &mut pb.get()[..4];
    g.internal_control(0x2080_2a08, p)?;
    let mthd_size = u64::from(fw::rd32(p, 0).map_err(|_| EINVAL)?);
    if mthd_size == 0 || mthd_size > 0x4_0000 {
        return Err(EINVAL);
    }
    let mthd = g.sys.alloc(mthd_size)?;
    g.mem.comptag_mode = comptag_mode(g);
    let config = GrBootstrap {
        client: CLIENT,
        device: DEVICE,
        subdevice: SUBDEV,
        group: GROUP,
        vas: VAS,
        channel: CHANNEL,
        object: COMPUTE,
        class: CLASS,
        retained: true,
        ring_va: RING_VA,
        ring_pa: g.vram_clear.ring,
        ring_bytes: RING_BYTES,
        gpfifo_va: RING_VA + GPFIFO,
        fb_va: FB_VA,
        fb_compr_va: if g.mem.comptag_mode != 0 { FB_COMPR_VA } else { 0 },
    };
    let mut client_live = false;
    g.vram_clear.stage = CLASS;
    let result = gr_bootstrap(
        g,
        main,
        patch,
        ctx,
        inst,
        g.vram_clear.userd,
        CHID,
        mthd,
        mthd_size,
        &mut client_live,
        &config,
    );
    g.vram_clear.client_live = client_live;
    result?;
    for i in 0..compute::CODE.len() / 4 {
        g.mem.wr32(
            g.vram_clear.ring + CODE + (i as u64) * 4,
            fw::rd32(compute::CODE, i * 4).map_err(|_| EINVAL)?,
        );
    }
    g.mem.fb_flush()?;
    g.vram_clear.stage = 0xa06f_0103;
    let p = &mut pb.get()[..3];
    fw::zero(p);
    p[0] = 1;
    status(g.pci, g.rm_control(CLIENT, CHANNEL, 0xa06f_0103, p)?)?;
    g.vram_clear.phase = READY;
    ga10x_gsp::note(
        g.pci,
        b"compute clear: channel ready (chid, token)\0",
        u64::from(CHID),
        u64::from(g.vram_clear.token),
        0,
        0,
    );
    Ok(())
}

/// The comptagline mode of `NV2080_CTRL_INTERNAL_MEMSYS_GET_STATIC_CONFIG` (`kgmmuFieldSetKindCompTags_IMPL`
/// needs one of the two); 0 when GSP-RM reports neither or disables compbit backing.
#[inline(never)]
fn comptag_mode(g: &mut Ga10xGpu) -> u8 {
    let Ok(mut pb) = crate::ga10x_mem::params(40) else {
        return 0;
    };
    let p = &mut pb.get()[..40];
    if g.internal_control(0x2080_0a1c, p).is_err() {
        return 0;
    }
    let (one, raw, no_backing) = (p[0] != 0, p[2] != 0, p[3] != 0);
    ga10x_gsp::note(
        g.pci,
        b"compression: memory system (one-to-one, raw, compbit backing off, page shift)\0",
        u64::from(one),
        u64::from(raw),
        u64::from(no_backing),
        u64::from(fw::rd32(p, 24).unwrap_or(0)),
    );
    match (no_backing, raw, one) {
        (true, _, _) => 0,
        (_, true, _) => crate::ga10x_mem::COMPTAG_RAW,
        (_, _, true) => crate::ga10x_mem::COMPTAG_ONE_TO_ONE,
        _ => 0,
    }
}

/// Builds the private channel on first use; a failure is logged with `what` and leaves it unavailable.
#[inline(never)]
fn ensure_setup(g: &mut Ga10xGpu, what: &'static [u8]) {
    if g.vram_clear.phase == 0 {
        if let Err(err) = setup(g) {
            ga10x_gsp::error(g.pci, what, err as u64, u64::from(g.vram_clear.stage), 0, 0);
        }
    }
}

pub(crate) fn supported(g: &Ga10xGpu) -> bool {
    !g.gmc()
        && g.boot_id().profile().is_some_and(|p| {
            p.family == nv_rs_core::gpu::chip_arch::ArchFamily::Ampere
                && matches!(p.boot42_impl, 2 | 6)
        })
}

/// Before the private GR channel exists, GSP's synchronous memory utility can
/// clear large global buffers. Any uncertain publication aborts bring-up; the
/// reservation remains charged until firmware has stopped.
#[inline(never)]
pub(crate) fn alloc_boot(
    g: &mut Ga10xGpu,
    bytes: u64,
    align: u64,
    enabled: &mut bool,
) -> Result<u64, i32> {
    if !*enabled || bytes < 0x1_0000 {
        return g.mem.alloc(bytes, align).ok_or(ENOMEM);
    }
    let mut p = crate::ga10x_mem::params(fw::GSP_MEMSET_BYTES)?;
    let phys = g.mem.reserve_uninitialized(bytes, align).ok_or(ENOMEM)?;
    if fw::gsp_memset_params(p.get(), phys, bytes, 0, bytes, 0).is_err() {
        g.mem.free(phys, bytes);
        return Err(EINVAL);
    }
    // The internal pool is outside the client heap. Verify that the firmware
    // actually clears this aperture, rather than accepting an ineffective request.
    // Drain the CPU writes before the firmware is allowed to overwrite them.
    g.mem.wr64(phys, 0xa55a_5aa5_a55a_5aa5);
    g.mem.wr64(phys + bytes - 8, 0x5aa5_a55a_5aa5_a55a);
    g.mem.fb_flush()?;
    let (c, s) = (g.mem.info.client, g.mem.info.subdevice);
    match g.rm_control_staged(c, s, fw::GSP_MEMSET_COMMAND, p.get()) {
        Ok(0) => {
            if g.mem.rd64(phys) != 0 || g.mem.rd64(phys + bytes - 8) != 0 {
                return Err(EIO);
            }
            return Ok(phys);
        }
        Ok(0x56) | Err((_, false)) => *enabled = false,
        Ok(_) => return Err(EREMOTEIO),
        Err((err, true)) => return Err(err),
    }
    // Only a definite refusal or an unpublished request may use the CPU path.
    if let Err(err) = g.mem.fill(phys, 0, bytes) {
        g.mem.free(phys, bytes);
        return Err(err);
    }
    Ok(phys)
}

#[inline(never)]
pub(crate) fn zero(g: &mut Ga10xGpu, phys: u64, bytes: u64) -> Result<(), i32> {
    if g.vram_clear.poisoned() {
        return Err(EIO);
    }
    if !supported(g) || bytes < 0x10_0000 || phys & 0xfff != 0 || bytes & 15 != 0 {
        return g.mem.zero(phys, bytes);
    }
    if phys
        .checked_add(bytes)
        .is_none_or(|end| end > g.mem.info.fb_length)
    {
        return Err(EINVAL);
    }
    ensure_setup(g, b"compute clear: setup unavailable, CPU fallback\0");
    if g.vram_clear.phase != READY {
        return g.mem.zero(phys, bytes);
    }
    submit(g, phys, bytes)
}

/// What a scrub of a range granted with a compressible kind came to.
#[derive(Clone, Copy, PartialEq, Eq)]
pub(crate) enum Scrub {
    Done,
    /// No way to reset compression state here: the caller grants an uncompressed kind instead.
    Unsupported,
    Failed,
}

/// Zeroes a range granted with a compressible kind through `FB_COMPR_VA`, the FB alias of
/// `memmgrMemUtilsMapFbAlias_GM107` with the kind of `memmgrGetPteKindForScrubber_TU102`. Only a write
/// through that kind resets compression state; a CPU fill cannot.
#[inline(never)]
pub(crate) fn zero_compressible(g: &mut Ga10xGpu, phys: u64, bytes: u64) -> Scrub {
    if g.vram_clear.poisoned() || !supported(g) || (phys | bytes) & 0xffff != 0 {
        return Scrub::Unsupported;
    }
    if bytes == 0 {
        return Scrub::Done;
    }
    if phys
        .checked_add(bytes)
        .is_none_or(|end| end > g.mem.info.fb_length & !0xffff)
    {
        return Scrub::Failed;
    }
    ensure_setup(
        g,
        b"compute clear: setup unavailable, no compressible scrub\0",
    );
    if g.vram_clear.phase != READY || g.mem.comptag_mode == 0 {
        return Scrub::Unsupported;
    }
    match submit_at(g, FB_COMPR_VA, phys, bytes) {
        Ok(()) => Scrub::Done,
        Err(_) => Scrub::Failed,
    }
}

/// Internal GR buffers retain the existing clear-before-promote contract. Never
/// initialize the private channel here: its golden bootstrap itself allocates GR
/// buffers. Only an already-ready channel may replace the CPU fill.
#[inline(never)]
pub(crate) fn alloc_context(g: &mut Ga10xGpu, bytes: u64) -> Result<u64, i32> {
    if g.vram_clear.poisoned() {
        return Err(EIO);
    }
    if g.vram_clear.phase != READY {
        return g.mem.alloc(bytes, 0x1000).ok_or(ENOMEM);
    }
    let phys = g.mem.reserve_uninitialized(bytes, 0x1000).ok_or(ENOMEM)?;
    if let Err(err) = submit(g, phys, fw::align_up(bytes, 0x1000)) {
        // Once GP_PUT may have exposed work, no allocator may reuse these pages.
        // Keeping the reservation in the GPU-lifetime pool also keeps teardown safe.
        if !g.vram_clear.poisoned() {
            g.mem.free(phys, bytes);
        }
        return Err(err);
    }
    Ok(phys)
}

#[inline(never)]
fn submit(g: &mut Ga10xGpu, phys: u64, bytes: u64) -> Result<(), i32> {
    submit_at(g, FB_VA, phys, bytes)
}

/// Clears `[phys, phys + bytes)` through the framebuffer window at `window` (`FB_VA` or `FB_COMPR_VA`).
#[inline(never)]
fn submit_at(g: &mut Ga10xGpu, window: u64, mut phys: u64, mut bytes: u64) -> Result<(), i32> {
    while bytes != 0 {
        let count = bytes.min(256 << 20) as u32;
        let put = (g.vram_clear.put + 1) % 32;
        let seq = g.vram_clear.seq.wrapping_add(1).max(1);
        let launch = compute::validate(
            Bindings {
                code: RING_VA + CODE,
                constants: RING_VA + CONSTANTS,
                output: window + phys,
                qmd: RING_VA + QMD,
                completion: RING_VA + COMPLETION,
            },
            count,
        )
        .map_err(|_| EINVAL)?;
        let payload = NonZeroU32::new(seq).ok_or(EINVAL)?;
        constants(g, launch);
        let mut storage = core::mem::MaybeUninit::<[u32; compute::PUSH_WORDS]>::uninit();
        let words = crate::native_program::init_words(&mut storage);
        compute::write_pushbuffer(words, launch, payload).map_err(|_| EINVAL)?;
        let pb_off = u64::from(put) * 1024;
        g.mem.wr32_words(g.vram_clear.ring + pb_off, words);
        let host = ce::host_release_words(RING_VA + HOST, put);
        g.mem.wr32_words(
            g.vram_clear.ring + pb_off + (compute::PUSH_WORDS as u64) * 4,
            &host,
        );
        let n = compute::PUSH_WORDS + host.len();
        let entry = ce::encode_gpfifo_entry_user(RING_VA + pb_off, n as u32);
        // channelFillGpFifo places the entry at the previous PUT slot.
        g.mem.wr32_words(
            g.vram_clear.ring + GPFIFO + u64::from(g.vram_clear.put) * 8,
            &entry,
        );
        g.mem.fb_flush()?;
        // GP_PUT may expose work before the doorbell: fail closed from here.
        g.vram_clear.phase = POISONED;
        g.mem.wr32(g.vram_clear.userd + 0x8c, put);
        // A failed flush cannot withdraw GP_PUT; the completion poll decides.
        if let Err(err) = g.mem.fb_flush() {
            ga10x_gsp::error(
                g.pci,
                b"compute clear: GP_PUT flush failed, polling completion (errno, phys, seq, put)\0",
                err as u64,
                phys,
                u64::from(seq),
                u64::from(put),
            );
        }
        // GA100 HAL: PF virtualRegPhysOffset 0xb80000 + DOORBELL 0x30090.
        g.mem.regs.wr(0xbb_0090, g.vram_clear.token);
        let done = ga10x_gsp::poll_busy(ga10x_gsp::GPU_TIMEOUT_US, || {
            g.mem.rd32(g.vram_clear.ring + COMPLETION) == seq
                && g.mem.rd32(g.vram_clear.ring + HOST) == put
        });
        if !done {
            ga10x_gsp::error(
                g.pci,
                b"compute clear: observed QMD, HOST, GP_GET, GP_PUT\0",
                u64::from(g.mem.rd32(g.vram_clear.ring + COMPLETION)),
                u64::from(g.mem.rd32(g.vram_clear.ring + HOST)),
                u64::from(g.mem.rd32(g.vram_clear.userd + 0x88)),
                u64::from(g.mem.rd32(g.vram_clear.userd + 0x8c)),
            );
            ga10x_gsp::error(
                g.pci,
                b"compute clear: completion unconfirmed, VRAM quarantined\0",
                phys,
                u64::from(count),
                u64::from(seq),
                u64::from(put),
            );
            return Err(EIO);
        }
        g.vram_clear.put = put;
        g.vram_clear.seq = seq;
        g.vram_clear.phase = READY;
        phys += u64::from(count);
        bytes -= u64::from(count);
    }
    Ok(())
}

#[inline(never)]
fn constants(g: &Ga10xGpu, launch: compute::Validated) {
    let mut storage = core::mem::MaybeUninit::<[u32; compute::CONSTANT_WORDS]>::uninit();
    let words = crate::native_program::init_words(&mut storage);
    compute::write_constants(words, launch);
    g.mem.wr32_words(g.vram_clear.ring + CONSTANTS, words);
}

pub(crate) fn stop(g: &mut Ga10xGpu) {
    if g.vram_clear.client_live {
        if g.rm_free(CLIENT, 0, CLIENT) != Ok(0) {
            ga10x_gsp::error(
                g.pci,
                b"compute clear: client free unconfirmed; retain until GSP stops\0",
                0,
                0,
                0,
                0,
            );
        }
        g.vram_clear.client_live = false;
    }
    // No buffers are recycled here, even after a successful client free.
    // GPU shutdown owns VRAM; SysPool closes only after GSP DMA is stopped.
}
