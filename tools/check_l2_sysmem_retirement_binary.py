#!/usr/bin/env python3
"""Instruction oracle: the original 580 L2 retirement of system memory against nvdriver's.

Executes kmemsysCacheOp_GM200 (`_nv041575rm`), kmemsysDoCacheOp_GM107 (`_nv041588rm`) and the
virtual-function L2_SYSMEM_INVALIDATE accessors (`_nv041704rm` write, `_nv041674rm` read) of the
reference nv-kernel.o_binary under unicorn, with a register fixture, and compares the register
sequence and outcome with `nv_rs_core::mmu::uflush::evict_sysmem` (modelled in `nvdriver`).

    NV_RS_580_BINARY=... python3 -I tools/check_l2_sysmem_retirement_binary.py [--check]
"""
from __future__ import annotations

import hashlib
import json
import struct
import sys
import warnings
from pathlib import Path

warnings.filterwarnings("ignore", category=UserWarning)
from elftools.elf.elffile import ELFFile  # noqa: E402
from elftools.elf.relocation import RelocationSection  # noqa: E402
from unicorn import UC_ARCH_X86, UC_HOOK_CODE, UC_MODE_64, Uc  # noqa: E402
from unicorn.x86_const import (UC_X86_REG_ECX, UC_X86_REG_EDX, UC_X86_REG_R8D,  # noqa: E402
                               UC_X86_REG_RAX, UC_X86_REG_RBP, UC_X86_REG_RCX, UC_X86_REG_RDI,
                               UC_X86_REG_RDX, UC_X86_REG_RIP, UC_X86_REG_RSI, UC_X86_REG_RSP)

sys.path.insert(0, str(Path(__file__).resolve().parent))
from _binary_path import resolve_580_binary  # noqa: E402

ROOT = Path(__file__).resolve().parents[1]
DIGEST = "5269a23ffba19a17fe16f076463e7ad4151254659441d1711bee6c6221ff6f4b"
CACHE_OP, DO_CACHE_OP, VF_WRITE, VF_READ = "_nv041575rm", "_nv041588rm", "_nv041704rm", "_nv041674rm"
EXECUTED = (CACHE_OP, DO_CACHE_OP, VF_WRITE, VF_READ)
TEXT, STUB, DATA, STACK = 0x10000000, 0x08000000, 0x40000000, 0x50000000
GPU, KMS, MEMDESC = DATA, DATA + 0x8000, DATA + 0x9000
END = STUB + 0xFFF0
# OBJGPU fields the executed code reads
GPU_IS_VIRTUAL, GPU_ACCESSIBLE, GPU_LOST, GPU_REG_ACCESS, GPU_VF_OFFSET = 0xE00, 0x915, 0x918, 0x4120, 0x416C
GPU_TIMEOUT_DATA, GPU_KERNEL_BUS = 0x1E08, 0x1F80
# KernelMemorySystem HAL slots
KMS_DO_CACHE_OP, KMS_VF_READ, KMS_VF_WRITE, KMS_PEER_READ, KMS_PEER_WRITE = 0x128, 0x130, 0x138, 0x140, 0x148
UNDEFINED, SYSTEM_MEMORY = 0, 1  # FB_CACHE_MEMORY_TYPE
INVALIDATE, WRITEBACK, EVICT = 1, 2, 3  # FB_CACHE_OP
ADDR_SYSMEM = 1
FLUSH_DIRTY, PF_VF_OFFSET = 0x70010, 0xB80000
NV_OK, NV_ERR_TIMEOUT = 0, 0x65


def _require(condition, message):
    if not condition:
        raise AssertionError(message)


def load(path):
    data = Path(path).read_bytes()
    _require(hashlib.sha256(data).hexdigest() == DIGEST, "unexpected nv-kernel.o_binary")
    elf = ELFFile(open(path, "rb"))
    symtab = elf.get_section_by_name(".symtab")
    text_index = next(i for i, s in enumerate(elf.iter_sections()) if s.name == ".text")
    syms = {s.name: s for s in symtab.iter_symbols() if s.name in EXECUTED}
    _require(set(syms) == set(EXECUTED), "an executed function is missing")
    ranges = [(s["st_value"], s["st_value"] + s["st_size"]) for s in syms.values()]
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
            if sym.name in syms:
                target = TEXT + sym["st_value"]
            else:
                target = stubs.setdefault(sym.name or f"sec{sym['st_shndx']}", STUB + 0x10 * len(stubs))
            if rel["r_info_type"] in (2, 4):
                struct.pack_into("<i", code, off, target + rel["r_addend"] - (TEXT + off))
            elif rel["r_info_type"] in (10, 11):
                struct.pack_into("<i", code, off, (target + rel["r_addend"]) & 0xFFFFFFFF)
    return bytes(code), {n: TEXT + s["st_value"] for n, s in syms.items()}, {v: k for k, v in stubs.items()}


def run(image, *, target=SYSTEM_MEMORY, op=INVALIDATE, aperture=None, busy=None, stuck=(), timeout_after=None,
        lost_after=None, vf_offset=PF_VF_OFFSET, error_reads=None):
    """`busy[reg]` busy reads before idle; `stuck` regs never idle; checkTimeout answers TIMEOUT from call
    `timeout_after` on; from read `lost_after` on every register reads all ones and the GPU is marked lost."""
    code, funcs, stubs = image
    busy = dict(busy or {})
    uc = Uc(UC_ARCH_X86, UC_MODE_64)
    uc.mem_map(TEXT, (len(code) + 0xFFF) & ~0xFFF)
    uc.mem_write(TEXT, code)
    uc.mem_map(STUB, 0x10000)
    uc.mem_write(STUB, b"\xcc" * 0x10000)
    uc.mem_map(DATA, 0x10000)
    uc.mem_map(STACK, 0x10000)
    gpu = bytearray(0x8000)
    gpu[GPU_ACCESSIBLE] = 1
    struct.pack_into("<I", gpu, GPU_VF_OFFSET, vf_offset)
    struct.pack_into("<Q", gpu, GPU_KERNEL_BUS, DATA + 0xA000)
    uc.mem_write(GPU, bytes(gpu))
    kms = bytearray(0x200)
    for slot, fn in ((KMS_DO_CACHE_OP, funcs[DO_CACHE_OP]), (KMS_VF_READ, funcs[VF_READ]),
                     (KMS_VF_WRITE, funcs[VF_WRITE]), (KMS_PEER_READ, STUB + 0xFFE0), (KMS_PEER_WRITE, STUB + 0xFFD0)):
        struct.pack_into("<Q", kms, slot, fn)
    uc.mem_write(KMS, bytes(kms))
    events, state = [], {"reads": 0, "checks": 0}

    def reg_read(reg):
        state["reads"] += 1
        if lost_after is not None and state["reads"] > lost_after:
            uc.mem_write(GPU + GPU_LOST, b"\x01")
            value = 0xFFFFFFFF
        elif reg in (error_reads or {}):
            value = error_reads[reg]
        elif reg in stuck:
            value = 3
        elif busy.get(reg, 0) > 0:
            busy[reg] -= 1
            value = 3
        else:
            value = 0
        events.append(("r", reg, value))
        return value

    def check_timeout():
        state["checks"] += 1
        status = NV_ERR_TIMEOUT if timeout_after is not None and state["checks"] >= timeout_after else NV_OK
        events.append(("check-timeout", status))
        return status

    handlers = {
        "_nv039553rm": lambda: events.append(("sysmembar",)),
        "_nv059509rm": lambda: events.append(("set-timeout",)),
        "_nv043705rm": lambda: aperture,
        "_nv047869rm": lambda: None,
        "_nv049819rm": lambda: None,
        "_nv059505rm": check_timeout,
        "_nv053907rm": lambda: reg_read(uc.reg_read(UC_X86_REG_ECX)),
        "_nv053912rm": lambda: events.append(("w", uc.reg_read(UC_X86_REG_ECX), uc.reg_read(UC_X86_REG_R8D))),
    }

    def on_code(_uc, address, _size, _data):
        if not STUB <= address < STUB + 0x10000:
            return
        if address == END:
            uc.emu_stop()
            return
        name = stubs.get(address)
        if name == "__x86_indirect_thunk_rax":
            uc.reg_write(UC_X86_REG_RIP, uc.reg_read(UC_X86_REG_RAX))
            return
        _require(name in handlers, f"reached an unmodelled call {name or hex(address)}")
        value = handlers[name]()
        if value is not None:
            uc.reg_write(UC_X86_REG_RAX, value)
        rsp = uc.reg_read(UC_X86_REG_RSP)
        uc.reg_write(UC_X86_REG_RSP, rsp + 8)
        uc.reg_write(UC_X86_REG_RIP, struct.unpack("<Q", uc.mem_read(rsp, 8))[0])

    rsp = STACK + 0x8000
    uc.mem_write(rsp, struct.pack("<Q", END))
    uc.reg_write(UC_X86_REG_RSP, rsp)
    uc.reg_write(UC_X86_REG_RBP, STACK + 0xC000)
    uc.reg_write(UC_X86_REG_RDI, GPU)
    uc.reg_write(UC_X86_REG_RSI, KMS)
    uc.reg_write(UC_X86_REG_RDX, MEMDESC if aperture is not None else 0)
    uc.reg_write(UC_X86_REG_RCX, target)
    uc.reg_write(UC_X86_REG_R8D, op)
    uc.hook_add(UC_HOOK_CODE, on_code)
    uc.emu_start(funcs[CACHE_OP], TEXT + 0xFFFFFFF, count=20000)
    _require(uc.reg_read(UC_X86_REG_RIP) == END, "did not return")
    return {"status": uc.reg_read(UC_X86_REG_RAX) & 0xFFFFFFFF, "events": events}


def nvdriver(*, busy=None, stuck=(), timeout_after=None, lost_after=None, error_reads=None):
    """`uflush::evict_sysmem` on the same fixture: sysmembar, one deadline, FLUSH_DIRTY then the VF invalidate at the
    physical function's fixed offset, one last read once the deadline passed; any timeout, PRI-error or all-ones read ends it
    with an error."""
    busy, events, reads, polls = dict(busy or {}), [("sysmembar",), ("set-timeout",)], 0, 0
    for reg in (FLUSH_DIRTY, PF_VF_OFFSET + 0xF00):
        events.append(("w", reg, 1))
        expired = False
        while True:
            reads += 1
            if lost_after is not None and reads > lost_after:
                events.append(("r", reg, 0xFFFFFFFF))
                return {"result": f"lost {reg:#x}", "events": events}
            value = 3 if reg in stuck or busy.get(reg, 0) > 0 else 0
            if value and reg not in stuck:
                busy[reg] -= 1
            value = (error_reads or {}).get(reg, value)
            events.append(("r", reg, value))
            if value == 0xFFFFFFFF or value & 0xFFF00000 == 0xBAD00000:
                return {"result": f"lost {reg:#x}", "events": events}
            if value & 3 == 0:
                break
            if expired:
                return {"result": f"timeout {reg:#x}", "events": events}
            polls += 1
            expired = timeout_after is not None and polls >= timeout_after
    return {"result": "ok", "events": events}


VF_INVALIDATE = PF_VF_OFFSET + 0xF00
CASES = [
    ("invalidate_idle", {}, {}),
    ("evict_idle", {"op": EVICT}, {}),
    ("memdesc_sysmem_resolves_target", {"target": UNDEFINED, "aperture": ADDR_SYSMEM}, {}),
    ("busy_then_idle", {}, {"busy": {FLUSH_DIRTY: 3, VF_INVALIDATE: 2}}),
    ("vf_invalidate_timeout", {}, {"stuck": (VF_INVALIDATE,), "timeout_after": 3}),
    ("dirty_flush_timeout", {}, {"stuck": (FLUSH_DIRTY,), "timeout_after": 3}),
    ("gpu_lost", {}, {"busy": {FLUSH_DIRTY: 1}, "lost_after": 1}),
    ("dirty_flush_pri_error", {}, {"error_reads": {FLUSH_DIRTY: 0xBADF1100}}),
    ("vf_invalidate_pri_error", {}, {"error_reads": {VF_INVALIDATE: 0xBADF1100}}),
    ("writeback_only_flushes_dirty", {"op": WRITEBACK}, None),
    ("vf_window_follows_virtual_reg_offset", {"vf_offset": 0x30000}, None),
]
# Where nvdriver is deliberately stricter: the original reports success, nvdriver keeps the pages.
STRICTER = {
    "dirty_flush_pri_error": "with a raw PRI-error fixture read, the original poll accepts clear busy bits; nvdriver refuses retirement",
    "vf_invalidate_pri_error": "with a raw PRI-error fixture read, the original poll accepts clear busy bits; nvdriver refuses retirement",
    "dirty_flush_timeout": "the original goes on to the VF invalidate under the expired timeout and returns its status",
    "gpu_lost": "the original returns NV_OK once it marked the GPU lost (OBJGPU 0x918), retiring nothing",
}


def main():
    image = load(resolve_580_binary(verify=True))
    results, ok = [], True
    for name, call, fixture in CASES:
        got = run(image, **call, **(fixture or {}))
        writes = [e[1] for e in got["events"] if e[0] == "w"]
        row = {"case": name, **{k: v if not isinstance(v, (dict, tuple)) else repr(v) for k, v in call.items()},
               "fixture": repr(fixture), "original_status": got["status"], "original_writes": [hex(w) for w in writes],
               "original_events": [list(map(lambda x: hex(x) if isinstance(x, int) else x, e)) for e in got["events"]]}
        if fixture is not None:
            want = nvdriver(**fixture)
            reg_events = [e for e in got["events"] if e[0] in ("sysmembar", "set-timeout", "w", "r")]
            row["nvdriver_result"] = want["result"]
            if name in STRICTER:
                row["stricter"] = STRICTER[name]
                row["matches"] = got["status"] == NV_OK and want["result"] != "ok"
            else:
                row["matches"] = reg_events == want["events"] and (got["status"] == NV_OK) == (want["result"] == "ok")
            ok &= row["matches"]
        results.append(row)
    rows = {r["case"]: r for r in results}
    ok &= rows["writeback_only_flushes_dirty"]["original_writes"] == [hex(FLUSH_DIRTY)]
    ok &= rows["vf_window_follows_virtual_reg_offset"]["original_writes"] == [hex(FLUSH_DIRTY), hex(0x30F00)]
    ok &= rows["vf_invalidate_timeout"]["original_status"] == NV_ERR_TIMEOUT
    report = {"binary_sha256": DIGEST, "executed": list(EXECUTED), "passed": ok, "cases": results}
    out = ROOT / "reports/l2-sysmem-retirement-oracle.json"
    text = json.dumps(report, indent=1) + "\n"
    if "--check" in sys.argv:
        if not out.is_file():
            raise SystemExit(f"oracle missing: {out}")
        if out.read_text() != text:
            raise SystemExit(f"oracle differs from the checked copy: {out}")
    else:
        out.write_text(text)
    for r in results:
        print(f"{r['case']:38} status={r['original_status']:#x} writes={','.join(r['original_writes']):22} "
              f"nvdriver={r.get('nvdriver_result', '-'):18} matches={r.get('matches', '-')}"
              f"{' STRICTER' if r.get('stricter') else ''}")
    print("PASS" if ok else "FAIL", out)
    return 0 if ok else 1


if __name__ == "__main__":
    sys.exit(main())
