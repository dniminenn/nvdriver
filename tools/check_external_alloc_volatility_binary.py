#!/usr/bin/env python3
"""Run the original 580.178.04 external-allocation PTE volatility selection and record VOL.

Executed original code: _nv046777rm (nvGpuOpsBuildExternalAllocPtes, the PTE builder that
nvGpuOpsGetExternalAllocPtes calls) from 0xaf6e3, just after the aperture helper returns, to the
join at 0xaf74a, and _nv043710rm (memdescGetGpuP2PCacheAttrib) on the peer branch; both from the
relocated .text of nv-kernel.o_binary. This is the inlined nvGpuOpsGetExternalAllocVolatility
(nv_gpu_ops.c:3630).

Fixture-supplied: the aperture helper's return value (eax at 0xaf6e3), the mapping info
(cachingType at +0), the locals isIndirectPeerSupported (+0x2c) and isBar1P2PSupported (+0x20),
and the memory descriptor (+0x74 _gpuCacheAttrib, +0x78 _gpuP2PCacheAttrib, +0x90 = 1 so the
getter takes its plain path). Every read of the descriptor is recorded.
No hardware is involved.
"""
import hashlib
import json
import struct
import sys
import warnings
from pathlib import Path

warnings.filterwarnings("ignore", category=UserWarning)
from elftools.elf.elffile import ELFFile  # noqa: E402
from elftools.elf.relocation import RelocationSection  # noqa: E402
from unicorn import UC_ARCH_X86, UC_HOOK_CODE, UC_HOOK_MEM_READ, UC_MODE_64, Uc  # noqa: E402
from unicorn.x86_const import (UC_X86_REG_EAX, UC_X86_REG_RBP, UC_X86_REG_RBX,  # noqa: E402
                               UC_X86_REG_RIP, UC_X86_REG_RSP)

sys.path.insert(0, str(Path(__file__).resolve().parent))
from _binary_path import resolve_580_binary  # noqa: E402

ROOT = Path(__file__).resolve().parents[1]
DIGEST = "5269a23ffba19a17fe16f076463e7ad4151254659441d1711bee6c6221ff6f4b"
BUILDER, GETTER = "_nv046777rm", "_nv043710rm"
ENTRY, JOIN = 0xAF6E3, 0xAF74A
TEXT, STUB, DATA, STACK = 0x10000000, 0x08000000, 0x40000000, 0x50000000
MEMDESC, INFO, LOCALS = DATA, DATA + 0x1000, DATA + 0x2000
CACHED, UNCACHED = 0, 1  # nv_memory_type.h
DEFAULT, FORCE_UNCACHED, FORCE_CACHED = 0, 1, 2  # UvmGpuCachingType
VIDEO, PEER, SYS_NONCOH, SYS_COH = 1, 2, 3, 4  # GMMU_APERTURE


def _require(condition, message):
    if not condition:
        raise AssertionError(message)


def load(path):
    data = Path(path).read_bytes()
    _require(hashlib.sha256(data).hexdigest() == DIGEST, "unexpected nv-kernel.o_binary")
    elf = ELFFile(open(path, "rb"))
    symtab = elf.get_section_by_name(".symtab")
    text_index = next(i for i, s in enumerate(elf.iter_sections()) if s.name == ".text")
    syms = {s.name: s for s in symtab.iter_symbols() if s.name in (BUILDER, GETTER)}
    ranges = [(syms[n]["st_value"], syms[n]["st_value"] + syms[n]["st_size"]) for n in (BUILDER, GETTER)]
    _require(ranges[0][0] <= ENTRY < JOIN < ranges[0][1], "entry/join outside the builder")
    code = bytearray(elf.get_section(text_index).data())
    stubs = {}
    for section in elf.iter_sections():
        if not isinstance(section, RelocationSection) or section["sh_info"] != text_index:
            continue
        for rel in section.iter_relocations():
            off = rel["r_offset"]
            if not any(lo <= off < hi for lo, hi in ranges):
                continue
            sym = symtab.get_symbol(rel["r_info_sym"])
            if sym.name == GETTER:
                target = TEXT + sym["st_value"]
            else:
                target = stubs.setdefault(sym.name or f"sec{sym['st_shndx']}", STUB + 0x10 * len(stubs))
            if rel["r_info_type"] in (2, 4):
                struct.pack_into("<i", code, off, target + rel["r_addend"] - (TEXT + off))
            elif rel["r_info_type"] == 11:
                struct.pack_into("<i", code, off, (target + rel["r_addend"]) & 0xFFFFFFFF)
    return bytes(code)


def run(code, *, caching, aperture, gpu_cache, p2p_cache, indirect=False, bar1=False):
    uc = Uc(UC_ARCH_X86, UC_MODE_64)
    size = (len(code) + 0xFFF) & ~0xFFF
    uc.mem_map(TEXT, size)
    uc.mem_write(TEXT, code)
    uc.mem_map(STUB, 0x10000)
    uc.mem_write(STUB, b"\xcc" * 0x10000)
    uc.mem_map(DATA, 0x10000)
    uc.mem_map(STACK, 0x10000)
    md = bytearray(0x100)
    struct.pack_into("<I", md, 0x74, gpu_cache)
    struct.pack_into("<I", md, 0x78, p2p_cache)
    struct.pack_into("<I", md, 0x90, 1)
    uc.mem_write(MEMDESC, bytes(md))
    uc.mem_write(INFO, struct.pack("<I", caching))
    loc = bytearray(0x100)
    loc[0x2C], loc[0x20] = int(indirect), int(bar1)
    loc[0x90] = 0xAA  # VOL output byte; 0xaa means not written
    uc.mem_write(LOCALS, bytes(loc))
    rsp = STACK + 0x8000
    uc.mem_write(rsp + 0x58, struct.pack("<Q", INFO))
    uc.reg_write(UC_X86_REG_RSP, rsp)
    uc.reg_write(UC_X86_REG_RBP, LOCALS)
    uc.reg_write(UC_X86_REG_RBX, MEMDESC)
    uc.reg_write(UC_X86_REG_EAX, aperture)
    reads, trace = [], []

    def on_read(_uc, _access, address, length, _value, _data):
        if MEMDESC <= address < MEMDESC + 0x100:
            reads.append(f"+{address - MEMDESC:#x}")

    def on_code(_uc, address, _size, _data):
        if STUB <= address < STUB + 0x10000:
            raise AssertionError(f"reached a stub at {address:#x}")
        trace.append(address)
        if address == TEXT + JOIN:
            uc.emu_stop()

    uc.hook_add(UC_HOOK_MEM_READ, on_read)
    uc.hook_add(UC_HOOK_CODE, on_code)
    uc.emu_start(TEXT + ENTRY, TEXT + 0xFFFFFFF, count=200)
    _require(uc.reg_read(UC_X86_REG_RIP) == TEXT + JOIN, "did not reach the join")
    vol = uc.mem_read(LOCALS + 0x90, 1)[0]
    _require(vol in (0, 1), "VOL byte not written")
    getter = TEXT + 0x5C1130
    return {"vol": bool(vol), "memdesc_reads": reads, "via_p2p_getter": getter in trace}


def open_source(caching, aperture, gpu_cache, p2p_cache, indirect, bar1):
    """nvGpuOpsGetExternalAllocVolatility, nv_gpu_ops.c:3630-3650."""
    if caching == DEFAULT:
        if aperture == PEER or indirect or bar1:
            return p2p_cache == UNCACHED
        return gpu_cache == UNCACHED
    return caching == FORCE_UNCACHED


def nvdriver(caching, aperture, gpu_cache):
    """decode_external_attrs (src/uvm/mmu_v2.rs) fed by backing_gpu_cacheable (src/rmapi/memory.rs)
    for a non-peer mapping: video memory is always cacheable there, system memory follows attr2."""
    gpu_cacheable = True if aperture == VIDEO else gpu_cache == CACHED
    cached = {FORCE_UNCACHED: False, FORCE_CACHED: True}.get(caching, gpu_cacheable)
    return not cached


# Video memory allocated GPU_CACHEABLE_NO is not tracked by nvdriver (unclaimed scope).
KNOWN_GAPS = {"vidmem_default_uncached"}


CASES = [
    ("sysmem_default_gpu_cacheable", dict(caching=DEFAULT, aperture=SYS_COH, gpu_cache=CACHED, p2p_cache=UNCACHED)),
    ("sysmem_default_gpu_uncached", dict(caching=DEFAULT, aperture=SYS_COH, gpu_cache=UNCACHED, p2p_cache=CACHED)),
    ("vidmem_default_cached", dict(caching=DEFAULT, aperture=VIDEO, gpu_cache=CACHED, p2p_cache=UNCACHED)),
    ("vidmem_default_uncached", dict(caching=DEFAULT, aperture=VIDEO, gpu_cache=UNCACHED, p2p_cache=CACHED)),
    ("force_uncached_over_cacheable", dict(caching=FORCE_UNCACHED, aperture=SYS_COH, gpu_cache=CACHED, p2p_cache=CACHED)),
    ("force_cached_over_uncached", dict(caching=FORCE_CACHED, aperture=SYS_COH, gpu_cache=UNCACHED, p2p_cache=UNCACHED)),
    ("peer_default_p2p_cached", dict(caching=DEFAULT, aperture=PEER, gpu_cache=UNCACHED, p2p_cache=CACHED)),
    ("peer_default_p2p_uncached", dict(caching=DEFAULT, aperture=PEER, gpu_cache=CACHED, p2p_cache=UNCACHED)),
    ("indirect_peer_default", dict(caching=DEFAULT, aperture=SYS_COH, gpu_cache=CACHED, p2p_cache=UNCACHED, indirect=True)),
    ("bar1_p2p_default", dict(caching=DEFAULT, aperture=SYS_NONCOH, gpu_cache=CACHED, p2p_cache=UNCACHED, bar1=True)),
    ("peer_force_cached", dict(caching=FORCE_CACHED, aperture=PEER, gpu_cache=UNCACHED, p2p_cache=UNCACHED)),
]


def main():
    path = resolve_580_binary(verify=True)
    code = load(path)
    results, ok = [], True
    for name, kw in CASES:
        got = run(code, **kw)
        full = {"indirect": False, "bar1": False, **kw}
        expect = open_source(full["caching"], full["aperture"], full["gpu_cache"], full["p2p_cache"],
                             full["indirect"], full["bar1"])
        peer_path = full["caching"] == DEFAULT and (full["aperture"] == PEER or full["indirect"] or full["bar1"])
        row = {"case": name, **{k: v for k, v in full.items()}, **got, "open_source_vol": expect,
               "matches_open_source": got["vol"] == expect}
        if full["aperture"] != PEER and not full["indirect"] and not full["bar1"]:
            row["nvdriver_vol"] = nvdriver(full["caching"], full["aperture"], full["gpu_cache"])
            row["matches_nvdriver"] = row["nvdriver_vol"] == got["vol"]
            row["known_gap"] = name in KNOWN_GAPS
            ok &= row["matches_nvdriver"] != row["known_gap"]
        if full["caching"] == DEFAULT:
            want = "+0x78" if peer_path else "+0x74"
            row["selector_ok"] = got["memdesc_reads"][-1:] == [want] and got["via_p2p_getter"] == peer_path
        else:
            row["selector_ok"] = not any(r in ("+0x74", "+0x78") for r in got["memdesc_reads"])
        ok &= row["matches_open_source"] and row["selector_ok"]
        results.append(row)
    report = {"binary_sha256": DIGEST, "executed": [f"{BUILDER} {ENTRY:#x}..{JOIN:#x}", GETTER],
              "passed": ok, "cases": results}
    out = ROOT / "reports/external-alloc-volatility-oracle.json"
    text = json.dumps(report, indent=1) + "\n"
    if "--check" in sys.argv:
        if not out.is_file():
            raise SystemExit(f"oracle missing: {out}")
        if out.read_text() != text:
            raise SystemExit(f"oracle differs from the checked copy: {out}")
    else:
        out.write_text(text)
    for r in results:
        print(f"{r['case']:32} vol={int(r['vol'])} reads={','.join(r['memdesc_reads']) or '-':12} "
              f"open={int(r['open_source_vol'])} nvdriver={r.get('nvdriver_vol', '-')!s:5} "
              f"selector_ok={r['selector_ok']}{' KNOWN_GAP' if r.get('known_gap') else ''}")
    print("PASS" if ok else "FAIL", out)
    return 0 if ok else 1


if __name__ == "__main__":
    sys.exit(main())
