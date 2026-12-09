#!/usr/bin/env python3
"""Execute original580 _nv044035rm GSP memset construction and bounds checks.

GPU lookup, physical-address/aperture getters, memset, logging and the final
physical-RM control are fixture boundaries. The original bounds checker and
parameter stores execute unchanged. No kernel or hardware is involved.
"""
import argparse,json,struct,sys
from pathlib import Path
sys.path.insert(0,str(Path(__file__).resolve().parent))
from rmapi_binary_emulator import Emulator,DIGEST

def require(ok,message):
    if not ok:raise RuntimeError(message)

def main():
    parser=argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--check',action='store_true')
    args=parser.parse_args()
    e=Emulator();state={};calls=[]
    for name in ('_nv049086rm','_nv005245rm'):
        e.install(name,lambda a:state['gpu'])
    e.install('_nv043705rm',lambda a:state['aperture'])
    e.install('_nv043721rm',lambda a:0x120000000)
    def memset(a):
        e.write(a[0],bytes([a[1]&255])*a[2]);return a[0]
    e.install('_nv052705rm',memset)
    for name in ('_nv047869rm','_nv046745rm','_nv046747rm','_nv046751rm'):
        e.install(name,lambda a:0)
    def control(a):
        require(a[:4]==[state['gpu']+0x4260,0x111,0x222,0x20800afa], 'control target/order mismatch')
        require(a[5]==96,'parameter length mismatch')
        calls.append(e.read(a[4],96).hex());return state['reply']
    e.install('_nv058056rm',control)
    rows=[]
    for name,aperture,offset,reply,want in (
        ('fbmem',2,4096,0,0),('sysmem_refused',1,4096,0,0x56),
        ('bounds_refused',2,4<<20,0,0x1f),('not_supported',2,4096,0x56,0x56),
        ('timeout_reply',2,4096,0x65,0x65)):
        e.reset();calls.clear()
        mm=e.allocate(256);gpu=e.allocate(0x5000);md=e.allocate(256);surface=e.allocate(16)
        state.update(gpu=gpu,aperture=aperture,reply=reply)
        e.wq(surface,md);e.wq(surface+8,offset);e.wq(md+0x30,4<<20);e.wd(md+0x7c,0)
        e.wb(gpu+0xe01,1);e.wd(gpu+0x423c,0x111);e.wd(gpu+0x4244,0x222)
        e.wq(gpu+0x4298,e.address_of('_nv058056rm'))
        rc=e.call('_nv044035rm',mm,surface,0x12345678,65536,1,0)&0xffffffff
        require(rc==want,f'{name}: status {rc:#x} != {want:#x}')
        expected=bytearray(96)
        struct.pack_into('<QQQIIQII',expected,48,0x120000000,4<<20,4096,2,0,65536,0x12345678,1)
        expected_calls=[expected.hex()] if aperture==2 and offset==4096 else []
        require(calls==expected_calls,f'{name}: captured parameter bytes differ')
        rows.append({'name':name,'status':rc,'params':list(calls),'passed':True})
    result={'original_sha256':DIGEST,'function':'_nv044035rm','command':'0x20800afa','parameter_bytes':96,'cases':rows}
    report=Path(__file__).resolve().parents[1]/'reports/gsp-memset-binary-oracle.json'
    if args.check:
        require(json.loads(report.read_text())==result,'committed report differs')
    else:report.write_text(json.dumps(result,indent=2)+'\n')
    print('GSP_MEMSET_ORACLE_PASS',len(rows))
if __name__=='__main__':main()
