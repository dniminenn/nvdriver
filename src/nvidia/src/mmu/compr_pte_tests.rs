use super::*;

#[test]
fn compressible_pte_carries_kind_and_comptagline_of_its_page() {
    // 64 KiB page at 0x1234_0000: comptagline 1 + (pa >> 16 & 0xfffff)
    let pa = 0x1_2340_0000u64;
    let pte = vram_pte(pa, 0x09, false, false);
    assert_eq!(pte >> 56, 0x09);
    assert_eq!((pte >> 36) & 0xf_ffff, 1 + ((pa >> 16) & 0xf_ffff));
    assert_eq!((pte >> 8) & 0x0fff_ffff, pa >> 12);
    assert_eq!(pte & 0xf, 1);
}

#[test]
fn uncompressed_pte_has_no_comptagline() {
    for kind in [0x00u8, 0x06, 0x0f] {
        let pte = vram_pte(0x2_0000_0000, kind, true, true);
        assert_eq!((pte >> 36) & 0xf_ffff, 0, "kind {kind:#x}");
        assert_eq!(pte & 0x4f, 0x49);
    }
}

#[test]
fn compressible_kinds_are_the_turing_set() {
    for kind in 0x08..=0x0eu8 {
        assert_ne!(comptag_field(kind, 0x10_0000), 0, "kind {kind:#x}");
    }
    assert_eq!(comptag_field(0x07, 0x10_0000), 0);
    assert_eq!(comptag_field(0x0f, 0x10_0000), 0);
}

#[test]
fn comptaglines_follow_the_64k_page_index() {
    let pa = 0x4000_0000u64;
    assert_eq!(comptag_field(0x08, pa), (1 + ((pa >> 16) & 0xf_ffff)) << 36);
    // consecutive 64 KiB pages get consecutive comptaglines
    assert_eq!(
        comptag_field(0x09, pa + PAGE_64K) - comptag_field(0x09, pa),
        1 << 36
    );
}

#[test]
fn span_check_refuses_anything_below_64k_granularity() {
    assert_eq!(check_span(0x4000_0000, 0x20_0000, 0x10_0000), status::OK);
    assert_eq!(check_span(0, 0, 0x1_0000), status::OK);
    assert_eq!(
        check_span(0x4000_1000, 0x20_0000, 0x10_0000),
        status::INVALID_ARGUMENT
    );
    assert_eq!(
        check_span(0x4000_0000, 0x20_1000, 0x10_0000),
        status::INVALID_ARGUMENT
    );
    assert_eq!(
        check_span(0x4000_0000, 0x20_0000, 0x10_1000),
        status::INVALID_ARGUMENT
    );
}

#[test]
fn page_address_survives_the_comptagline() {
    for pa in [0x20_0000u64, 0x1_2340_0000, 0x2_7fff_0000] {
        for kind in [0x06u8, 0x08, 0x09] {
            assert_eq!(vram_pte_addr(vram_pte(pa, kind, false, true)), pa);
        }
    }
}

#[test]
fn raw_mode_comptagline_is_one_for_every_page() {
    for pa in [0u64, 0x1_0000, 0x2_fff0_0000] {
        assert_eq!(comptag_field_mode(0x09, pa, true), 1 << 36);
    }
    assert_eq!(comptag_field_mode(0x06, 0x1_0000, true), 0);
    assert_eq!(
        comptag_field_mode(0x08, 0x1_0000, false),
        comptag_field(0x08, 0x1_0000)
    );
}
