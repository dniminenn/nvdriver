#!/usr/bin/env python3
"""Fault-inject production boot-buffer allocation with modeled allocator/RPC edges."""
import argparse
from pathlib import Path
import subprocess,tempfile
from test_ga10x_firmware_request import extract_item
FIXTURE=r'''
#![allow(dead_code)]
const EIO:i32=-5; const ENOMEM:i32=-12; const EINVAL:i32=-22; const EREMOTEIO:i32=-121;
mod fw {
 pub const GSP_MEMSET_BYTES:usize=96; pub const GSP_MEMSET_COMMAND:u32=0x20800afa;
 // Packing has its separate original-instruction oracle and core tests. Here
 // it is an infallible boundary, isolating reservation/publication behavior.
 pub fn gsp_memset_params(_: &mut[u8],_:u64,_:u64,_:u64,_:u64,_:u32)->Result<(),()>{Ok(())}
}
mod ga10x_mem {
 pub struct Params([u8;96]);
 impl Params { pub fn get(&mut self)->&mut[u8]{&mut self.0} }
 pub fn params(n:usize)->Result<Params,i32>{assert_eq!(n,96);Ok(Params([0;96]))}
}
struct Info { client:u32, subdevice:u32 }
struct Mem {info:Info, reserved:bool, fills:u32, frees:u32, allocations:u32, fail_fill:bool, fail_drain:bool, words:[u64;2], writes:usize}
impl Mem {
 fn wr64(&mut self,_:u64,v:u64){self.words[self.writes]=v;self.writes+=1;}
 fn rd64(&self,p:u64)->u64{self.words[usize::from(p!=0x2d8400000)]}
 fn fb_flush(&self)->Result<(),i32>{if self.fail_drain{Err(-110)}else{Ok(())}}
 fn reserve_uninitialized(&mut self,_:u64,_:u64)->Option<u64>{assert!(!self.reserved);self.reserved=true;Some(0x2d8400000)}
 fn alloc(&mut self,n:u64,a:u64)->Option<u64>{self.allocations+=1;let p=self.reserve_uninitialized(n,a)?;self.fill(p,0,n).ok()?;Some(p)}
 fn free(&mut self,_:u64,_:u64){assert!(self.reserved);self.reserved=false;self.frees+=1;}
 fn fill(&mut self,_:u64,v:u32,_:u64)->Result<(),i32>{assert_eq!(v,0);self.fills+=1;if self.fail_fill{Err(-5)}else{Ok(())}}
}
struct Ga10xGpu {mem:Mem,reply:Result<u32,(i32,bool)>,calls:u32, ineffective:bool}
impl Ga10xGpu {
 fn new(reply:Result<u32,(i32,bool)>)->Self{Self{mem:Mem{info:Info{client:1,subdevice:2},reserved:false,fills:0,frees:0,allocations:0,fail_fill:false,fail_drain:false,words:[0;2],writes:0},reply,calls:0,ineffective:false}}
 fn rm_control_staged(&mut self,c:u32,s:u32,cmd:u32,p:&mut[u8])->Result<u32,(i32,bool)>{assert_eq!((c,s,cmd,p.len()),(1,2,0x20800afa,96));self.calls+=1;if self.reply==Ok(0) && !self.ineffective {self.mem.words=[0;2];}self.reply}
}
@ALLOC@
#[test]
fn uncertain_completion_keeps_unpublished_reservation() {
 for reply in [Ok(0x40),Ok(0x65),Err((-110,true))] {
  let mut g=Ga10xGpu::new(reply);let mut enabled=true;
  assert!(alloc_boot(&mut g,0x20000,0x1000,&mut enabled).is_err());
  assert_eq!(g.calls,1);assert!(g.mem.reserved);assert_eq!((g.mem.fills,g.mem.frees),(0,0));
 }
}
#[test]
fn completion_publishes_and_known_refusal_clears_before_publish() {
 for reply in [Ok(0),Ok(0x56),Err((-12,false))] {
  let mut g=Ga10xGpu::new(reply);let mut enabled=true;
  assert_eq!(alloc_boot(&mut g,0x20000,0x1000,&mut enabled),Ok(0x2d8400000));
  assert!(g.mem.reserved);assert_eq!(g.mem.frees,0);
  assert_eq!(g.mem.fills,u32::from(reply!=Ok(0)));assert_eq!(enabled,reply==Ok(0));
 }
}
#[test]
fn refused_gpu_clear_and_failed_cpu_clear_release_only_unexposed_range() {
 let mut g=Ga10xGpu::new(Ok(0x56));g.mem.fail_fill=true;let mut enabled=true;
 assert_eq!(alloc_boot(&mut g,0x20000,0x1000,&mut enabled),Err(-5));
 assert!(!g.mem.reserved);assert_eq!(g.mem.frees,1);assert!(!enabled);
}
#[test]
fn ineffective_success_and_failed_cpu_drain_never_publish_or_release() {
 for failed_drain in [false,true] {
  let mut g=Ga10xGpu::new(Ok(0));g.ineffective=true;g.mem.fail_drain=failed_drain;let mut enabled=true;
  assert!(alloc_boot(&mut g,0x20000,0x1000,&mut enabled).is_err());
  assert!(g.mem.reserved);assert_eq!(g.mem.frees,0);
  assert_eq!(g.calls,u32::from(!failed_drain));
 }
}
#[test]
fn disabled_and_small_buffers_preserve_old_allocator() {
 for (mut enabled,bytes) in [(false,0x20000),(true,0x3000)] {
  let mut g=Ga10xGpu::new(Ok(0));
  assert!(alloc_boot(&mut g,bytes,0x1000,&mut enabled).is_ok());
  assert_eq!((g.calls,g.mem.allocations,g.mem.fills),(0,1,1));
 }
}
'''
SCOPE_FIXTURE=r"""
#![allow(dead_code)]
mod nv_rs_core { pub mod gpu { pub mod chip_arch {
 #[derive(Clone,Copy,PartialEq)] pub enum ArchFamily { Ampere, Other }
}}}
use nv_rs_core::gpu::chip_arch::ArchFamily;
#[derive(Clone,Copy)] struct Profile { family:ArchFamily,boot42_impl:u32 }
struct BootId { profile:Option<Profile> }
impl BootId { fn profile(&self)->Option<Profile>{self.profile} }
struct Ga10xGpu { gmc:bool, boot:BootId }
impl Ga10xGpu { fn gmc(&self)->bool{self.gmc} fn boot_id(&self)->&BootId{&self.boot} }
@SUPPORTED@
#[test]
fn only_ga102_ga106_without_gmc() {
 for family in [ArchFamily::Ampere,ArchFamily::Other] {
  for implementation in 0..9 {
   for gmc in [false,true] {
    let g=Ga10xGpu{gmc,boot:BootId{profile:Some(Profile{family,boot42_impl:implementation})}};
    assert_eq!(supported(&g),family==ArchFamily::Ampere && !gmc && [2,6].contains(&implementation));
   }
  }
 }
 assert!(!supported(&Ga10xGpu{gmc:false,boot:BootId{profile:None}}));
}
"""

def main():
 p=argparse.ArgumentParser(description=__doc__);p.add_argument('--rustc',default='rustc');a=p.parse_args()
 root=Path(__file__).resolve().parents[1]
 production=(root/'src/nvidia/kernel/ga10x_clear.rs').read_text()
 body=extract_item(production,r'^pub\(crate\) fn alloc_boot\(')
 supported=extract_item(production,r'^pub\(crate\) fn supported\(')
 with tempfile.TemporaryDirectory() as t:
  src=Path(t)/'boot_clear.rs';binary=Path(t)/'boot_clear_tests';src.write_text(FIXTURE.replace('@ALLOC@',body))
  subprocess.run([a.rustc,'--edition=2021','--test','-Dwarnings',str(src),'-o',str(binary)],check=True,timeout=60)
  subprocess.run([str(binary)],check=True,timeout=10)
  src.write_text(SCOPE_FIXTURE.replace('@SUPPORTED@',supported))
  subprocess.run([a.rustc,'--edition=2021','--test','-Dwarnings',str(src),'-o',str(binary)],check=True,timeout=60)
  subprocess.run([str(binary)],check=True,timeout=10)
if __name__=='__main__':main()
