#!/usr/bin/env python3
"""Compare the Rust RM clear encoder with original 580 channelFillCePb instructions.

No GPU access. Requires the user's reference binary and a compiled Rust fixture.
Build tests/offline/rm_ce_clear_fixture.rs and pass the resulting executable with --fixture,
as a path: --fixture ./rm_ce_clear_fixture or an absolute path.
Only non-secure FBMEM memset with completion is claimed, not channel setup.
"""
import argparse
import hashlib
import io
import itertools
import json
from pathlib import Path
import struct
import subprocess

from elftools.elf.elffile import ELFFile
from unicorn import Uc, UC_ARCH_X86, UC_MODE_64, UC_HOOK_CODE
from unicorn.x86_const import (UC_X86_REG_RDI, UC_X86_REG_RSI, UC_X86_REG_RDX,
                               UC_X86_REG_RCX, UC_X86_REG_R8, UC_X86_REG_RSP,
                               UC_X86_REG_RBP, UC_X86_REG_RAX, UC_X86_REG_RIP,
                               UC_X86_REG_R9)

DIGEST = '5269a23ffba19a17fe16f076463e7ad4151254659441d1711bee6c6221ff6f4b'
TEXT, DATA, STACK, END = 0x10000000, 0x40000000, 0x50000000, 0x60000000
CHANNEL, INFO, PB = DATA, DATA + 0x1000, DATA + 0x2000
WIDE_DIGEST = '62a48a597bd15ab16be0c19ea354bd4967069126030a398d24ea473a2128498c'


def symbol_code(data, name):
    elf = ELFFile(io.BytesIO(data))
    symbol = elf.get_section_by_name('.symtab').get_symbol_by_name(name)[0]
    section = elf.get_section(symbol['st_shndx'])
    return section.data()[symbol['st_value']:symbol['st_value'] + symbol['st_size']]


def original_wide_prefix(code, size):
    """Execute the original UVM remap emitter, stopping before memset_common.

    The Rust encoder deliberately combines this remap with RM's completion
    sequence. This is not a claim that original RM emits an eight-byte fill.
    """
    uc = Uc(UC_ARCH_X86, UC_MODE_64)
    for addr in (TEXT, DATA, STACK):
        uc.mem_map(addr, 0x10000)
    uc.mem_write(TEXT, code)
    uc.mem_write(DATA + 8, struct.pack('<Q', PB))
    for reg, value in ((UC_X86_REG_RDI, DATA), (UC_X86_REG_RCX, 0),
                       (UC_X86_REG_R8, size), (UC_X86_REG_RSP, STACK + 0x8000)):
        uc.reg_write(reg, value)
    # Skip __fentry__, stop at the tail call into memset_common.
    uc.emu_start(TEXT + 9, TEXT + 0x63, count=100)
    if uc.reg_read(UC_X86_REG_RIP) != TEXT + 0x63:
        raise RuntimeError('wide emitter did not reach its tail call')
    words = list(struct.unpack('<4I', uc.mem_read(PB, 16)))
    count = uc.reg_read(UC_X86_REG_R8)
    if words != [0x200381c0, 0, 0, 0x01030054] or count != size // 8 or uc.reg_read(UC_X86_REG_R9) != 8:
        raise RuntimeError('unexpected original UVM remap or element count')
    return words, count


def original(code, case):
    uc = Uc(UC_ARCH_X86, UC_MODE_64)
    for addr, size in ((TEXT, 0x1000), (DATA, 0x10000), (STACK, 0x10000), (END, 0x1000)):
        uc.mem_map(addr, size)
    uc.mem_write(TEXT, code)
    def write(addr, fmt, value):
        uc.mem_write(addr, struct.pack('<' + fmt, value))
    # OBJCHANNEL fields verified in _nv019345rm. Both GPU semaphores belong
    # to the pushbuffer allocation, at offsets 0x800 and 0x804.
    write(CHANNEL + 0x48, 'I', 1024)
    write(CHANNEL + 0x4c, 'I', 0x800)
    write(CHANNEL + 0x50, 'I', 0x804)
    write(CHANNEL + 0x5e, 'B', case['virtual'])
    write(CHANNEL + 0x78, 'Q', 0x100000)
    write(CHANNEL + 0x88, 'Q', 0x200000000)
    write(CHANNEL + 0xb8, 'Q', case['pb_va'])
    write(CHANNEL + 0xe8, 'Q', PB)
    write(CHANNEL + 0x100, 'I', case['class'])
    write(CHANNEL + 0x11c, 'I', case['class'])
    write(INFO + 8, 'Q', case['dst'])
    write(INFO + 0x18, 'I', case['bytes'])
    write(INFO + 0x20, 'I', case['payload'])
    write(INFO + 0x30, 'I', 2)  # ADDR_FBMEM
    write(STACK + 0x8000, 'Q', END)
    for reg, value in ((UC_X86_REG_RDI, CHANNEL), (UC_X86_REG_RSI, case['put']),
                       (UC_X86_REG_RDX, case['pipelined']), (UC_X86_REG_RCX, 1),
                       (UC_X86_REG_R8, INFO), (UC_X86_REG_RSP, STACK + 0x8000),
                       (UC_X86_REG_RBP, STACK + 0x4000)):
        uc.reg_write(reg, value)
    # This successful path is entirely inlined. Reject every CALL: diagnostics
    # or secure-copy helpers would mean the fixture left the claimed scope.
    def instruction(machine, address, size, _):
        if machine.mem_read(address, 1) == b'\xe8':
            raise RuntimeError(f'unexpected original callee at {address - TEXT:#x}')
    uc.hook_add(UC_HOOK_CODE, instruction)
    uc.emu_start(TEXT, END, count=10000)
    if uc.reg_read(UC_X86_REG_RIP) != END:
        raise RuntimeError('original did not return within instruction bound')
    length = uc.reg_read(UC_X86_REG_RAX)
    if length != 96:
        raise RuntimeError(f'unexpected pushbuffer length {length}')
    return list(struct.unpack('<24I', uc.mem_read(PB + case['put'] * 1024, length)))


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--binary', required=True)
    parser.add_argument('--fixture', required=True)
    parser.add_argument('--output', required=True)
    parser.add_argument('--uvm-binary', help='also verify the eight-byte remap against original UVM instructions')
    parser.add_argument('--check', action='store_true', help='compare with the existing report without writing it')
    args = parser.parse_args()
    data = Path(args.binary).read_bytes()
    if hashlib.sha256(data).hexdigest() != DIGEST:
        raise RuntimeError('unexpected reference binary SHA256')
    code = symbol_code(data, '_nv019345rm')
    wide_code = None
    if args.uvm_binary:
        wide_code = symbol_code(Path(args.uvm_binary).read_bytes(), 'uvm_hal_volta_ce_memset_8')
        if hashlib.sha256(wide_code).hexdigest() != WIDE_DIGEST:
            raise RuntimeError('unexpected original UVM function SHA256')
    rows = []
    for copy_class, virtual, pipelined, size in itertools.product(
            (0xc6b5, 0xc7b5), (0, 1), (0, 1), (1, 4096, 64 << 20, 256 << 20)):
        case = {'class': copy_class, 'virtual': virtual, 'pipelined': pipelined,
                'bytes': size, 'dst': 0x3456000, 'pb_va': 0x123400000,
                'payload': 0xabc01234, 'put': 3}
        expected = original(code, case)
        dst = case['dst'] + (0x200000000 - 0x100000 if virtual else 0)
        values = (case['class'], dst, size, virtual, pipelined,
                  case['pb_va'] + 0x804, case['payload'], case['pb_va'] + 0x800, case['put'])
        actual = json.loads(subprocess.check_output([args.fixture, *map(str, values)], text=True))
        if actual != expected:
            raise RuntimeError(f'encoder mismatch: {case}: {actual} != {expected}')
        rows.append({'case': case, 'passed': True, 'words': expected})
    report = {'binary_sha256': DIGEST,
              'function': '_nv019345rm', 'cases': rows, 'passed': True}
    if wide_code is not None:
        wide_rows = []
        for row in rows:
            case = dict(row['case'])
            case['bytes'] = max(8, case['bytes'])
            expected = original(code, case)
            remap, count = original_wide_prefix(wide_code, case['bytes'])
            expected[2] += 1 << 16  # SET_REMAP_CONST_A now writes A and B.
            expected[5] = remap[3]
            expected[12] = count
            expected.insert(4, remap[2])
            dst = case['dst'] + (0x200000000 - 0x100000 if case['virtual'] else 0)
            values = (case['class'], dst, case['bytes'], case['virtual'], case['pipelined'],
                      case['pb_va'] + 0x804, case['payload'], case['pb_va'] + 0x800, case['put'], 8)
            actual = json.loads(subprocess.check_output([args.fixture, *map(str, values)], text=True))
            if actual != expected:
                raise RuntimeError(f'wide encoder mismatch: {case}: {actual} != {expected}')
            wide_rows.append({'case': case, 'passed': True, 'words': expected})
        report['wide'] = {'function_sha256': WIDE_DIGEST,
                          'scope': 'UVM eight-byte remap and element count combined with RM launch/completion',
                          'cases': wide_rows}
    if args.check:
        if json.loads(Path(args.output).read_text()) != report:
            raise RuntimeError('committed oracle report differs from this execution')
    else:
        Path(args.output).write_text(json.dumps(report, indent=2) + '\n')
    print(f'{len(rows)} original-instruction comparisons passed')


if __name__ == '__main__':
    main()
