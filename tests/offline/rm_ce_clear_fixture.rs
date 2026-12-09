//! Standalone host fixture for the original-instruction oracle; never loads a module.
#[allow(dead_code)]
#[path = "../../src/nvidia/src/gpu/gv100_ce_scrub.rs"]
mod ce;

fn main() {
    let a: Vec<u64> = std::env::args()
        .skip(1)
        .map(|s| s.parse().unwrap())
        .collect();
    assert!(a.len() == 9 || a.len() == 10);
    let p = ce::RmClear {
        class: a[0].try_into().unwrap(),
        dst: a[1],
        bytes: a[2].try_into().unwrap(),
        virtual_dst: a[3] != 0,
        pipelined: a[4] != 0,
        completion_va: a[5],
        completion_value: a[6].try_into().unwrap(),
        host_va: a[7],
        put_index: a[8].try_into().unwrap(),
    };
    let mut out = [0; 25];
    let count = if a.len() == 10 && a[9] == 8 {
        p.encode_8byte_zero(&mut out)
    } else {
        p.encode(&mut out)
    }
    .expect("valid oracle fixture");
    println!("{:?}", &out[..count]);
}
