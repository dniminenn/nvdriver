//! Compressible video-memory mappings in MMU v2 page tables: 2 MiB and 64 KiB entries only, each with its comptagline.
use super::tests::with_v2_space;
use super::*;

const VA: u64 = 0x2_0000_0000;
const PA: u64 = 0x4000_0000;

/// [`with_v2_space`] on a memory system with one comptagline per 64 KiB page, as GA102 and GA106 report.
fn with_compr_space(body: impl FnOnce(&mut Ga10xMem, u64)) {
    with_v2_space(|mem, root| {
        mem.comptag_mode = COMPTAG_ONE_TO_ONE;
        body(mem, root);
    });
}

fn kind_of(entry: u64) -> u8 {
    (entry >> 56) as u8
}

/// Takes every free page of the area; [`give_back`] frees them.
fn exhaust(mem: &mut Ga10xMem) -> std::vec::Vec<u64> {
    let mut pages = std::vec::Vec::new();
    while let Some(page) = mem.alloc(0x1000, 0x1000) {
        pages.push(page);
    }
    pages
}

fn give_back(mem: &mut Ga10xMem, pages: std::vec::Vec<u64>) {
    for page in pages {
        mem.free(page, 0x1000);
    }
}

#[test]
fn two_mib_page_is_one_leaf_with_kind_and_comptagline() {
    with_compr_space(|mem, root| {
        mem.map4k_range_vram_flags_tracked(root, VA, PA, 512, 0x09, false, false)
            .unwrap();
        let pd0 = mem.find_pd0(root, VA).unwrap();
        let low = mem.rd64(pd0);
        assert_eq!(low, compr_pte::vram_pte(PA, 0x09, false, false));
        assert_eq!(kind_of(low), 0x09);
        assert_eq!((low >> 36) & 0xf_ffff, 1 + ((PA >> 16) & 0xf_ffff));
        assert_eq!(mem.rd64(pd0 + 8), 0);
    });
}

#[test]
fn sixty_four_k_pages_carry_one_comptagline_each() {
    with_compr_space(|mem, root| {
        let pa = PA + 0x1_0000;
        mem.map4k_range_vram_flags_tracked(root, VA + 0x1_0000, pa, 48, 0x08, true, true)
            .unwrap();
        let pd0 = mem.find_pd0(root, VA).unwrap();
        let low = mem.rd64(pd0);
        assert_eq!(low & 1, 0);
        let big = mem.pde_target(low).expect("a Big-PT");
        assert_eq!(mem.rd64(big), 0);
        for i in 0..3u64 {
            let e = mem.rd64(big + (1 + i) * 8);
            assert_eq!(
                e,
                compr_pte::vram_pte(pa + i * 0x1_0000, 0x08, true, true),
                "page {i}"
            );
            assert_eq!(compr_pte::vram_pte_addr(e), pa + i * 0x1_0000);
        }
        assert_eq!(mem.rd64(pd0 + 8), 0, "no 4 KiB table");
    });
}

#[test]
fn unaligned_compressible_mappings_are_refused_before_any_write() {
    for (va, pa, pages) in [
        (VA + 0x1000, PA, 16u64),
        (VA, PA + 0x1000, 16),
        (VA, PA, 15),
    ] {
        with_compr_space(|mem, root| {
            let used = mem.int_used;
            assert_eq!(
                mem.map4k_range_vram_flags_tracked(root, va, pa, pages, 0x09, false, false),
                Err((EINVAL, 0))
            );
            assert_eq!(mem.int_used, used, "no table made");
            assert_eq!(mem.find_pd0(root, va), None);
        });
    }
}

/// Without a comptagline mode from GSP-RM's memory system there is no valid comptagline to write.
#[test]
fn a_compressible_mapping_needs_the_comptagline_mode() {
    with_v2_space(|mem, root| {
        assert_eq!(mem.comptag_mode, 0);
        assert_eq!(
            mem.map4k_range_vram_flags_tracked(root, VA, PA, 512, 0x09, false, false),
            Err((EINVAL, 0))
        );
        assert_eq!(mem.find_pd0(root, VA), None);
        // raw mode: the hardware keeps the tags, and every entry carries comptagline 1
        mem.comptag_mode = COMPTAG_RAW;
        mem.map4k_range_vram_flags_tracked(root, VA, PA, 512 + 32, 0x09, false, false)
            .unwrap();
        let pd0 = mem.find_pd0(root, VA).unwrap();
        assert_eq!((mem.rd64(pd0) >> 36) & 0xf_ffff, 1);
        let big = mem.pde_target(mem.rd64(pd0 + 16)).expect("a Big-PT");
        for i in 0..2u64 {
            let e = mem.rd64(big + i * 8);
            assert_eq!((kind_of(e), (e >> 36) & 0xf_ffff), (0x09, 1), "page {i}");
            assert_eq!(compr_pte::vram_pte_addr(e), PA + 0x20_0000 + i * 0x1_0000);
        }
    });
}

#[test]
fn compressible_pages_coexist_with_4k_pages_in_the_same_slot() {
    with_compr_space(|mem, root| {
        // 4 KiB uncompressed pages first, then a compressible 64 KiB page elsewhere in the 2 MiB slot.
        mem.map4k_range_vram_flags_tracked(root, VA + 0x8000, 0x5000_8000, 2, 0x06, false, false)
            .unwrap();
        mem.map4k_range_vram_flags_tracked(
            root,
            VA + 0x4_0000,
            PA + 0x4_0000,
            16,
            0x09,
            false,
            false,
        )
        .unwrap();
        let pd0 = mem.find_pd0(root, VA).unwrap();
        let small = mem.pde_target(mem.rd64(pd0 + 8)).expect("a Small-PT");
        let big = mem.pde_target(mem.rd64(pd0)).expect("a Big-PT");
        assert_eq!(kind_of(mem.rd64(small + 8 * 8)), 0x06);
        assert_eq!(
            compr_pte::vram_pte_addr(mem.rd64(small + 9 * 8)),
            0x5000_9000
        );
        assert_eq!(
            mem.rd64(big + 4 * 8),
            compr_pte::vram_pte(PA + 0x4_0000, 0x09, false, false)
        );
        // the small table holds nothing under the 64 KiB page
        for i in 0x40..0x50u64 {
            assert_eq!(mem.rd64(small + i * 8), 0);
        }
    });
}

/// `dmaUpdateVASpace_GM107` never maps a compressible surface with 4 KiB pages, so nothing splits its entries into them:
/// a 4 KiB mapping into a compressible 2 MiB or 64 KiB page is refused and the page stays as it is.
#[test]
fn a_4k_mapping_into_a_compressible_page_is_refused() {
    with_compr_space(|mem, root| {
        mem.map4k_range_vram_flags_tracked(root, VA, PA, 512, 0x09, false, false)
            .unwrap();
        mem.map4k_range_vram_flags_tracked(root, VA + 0x20_0000, PA, 16, 0x08, false, false)
            .unwrap();
        let pd0 = mem.find_pd0(root, VA).unwrap();
        let leaf = mem.rd64(pd0);
        let big = mem.pde_target(mem.rd64(pd0 + 16)).expect("a Big-PT");
        let entry = mem.rd64(big);
        for va in [VA + 0x3000, VA + 0x20_0000 + 0x3000] {
            assert_eq!(
                mem.map4k_range_vram_flags_tracked(root, va, 0x5000_3000, 1, 0x06, false, false),
                Err((EINVAL, 0))
            );
            assert_eq!(
                mem.map4k_range_sysmem_flags_tracked(root, va, &[0x7000_0000], 0, false, true),
                Err((EINVAL, 0))
            );
            assert_eq!(mem.map4k(root, va, 0x5000_3000, false), Err(EINVAL));
        }
        assert_eq!((mem.rd64(pd0), mem.rd64(big)), (leaf, entry));
    });
}

#[test]
fn failed_mapping_reports_the_written_prefix_and_rolls_back() {
    with_compr_space(|mem, root| {
        // first slot: one 2 MiB leaf; second slot needs a Big-PT, and the allocator is exhausted
        mem.map4k_range_vram_flags_tracked(
            root,
            VA + 0x40_0000,
            0x6000_0000,
            1,
            0x06,
            false,
            false,
        )
        .unwrap();
        let taken = exhaust(mem);
        let r = mem.map4k_range_vram_flags_tracked(root, VA, PA, 512 + 16, 0x09, false, false);
        assert_eq!(r, Err((ENOMEM, 512)));
        give_back(mem, taken);
        let pd0 = mem.find_pd0(root, VA).unwrap();
        assert_eq!(kind_of(mem.rd64(pd0)), 0x09);
        assert_eq!(mem.unmap4k_range_opt(root, VA, 512, false), Ok(()));
        assert_eq!(mem.rd64(pd0), 0);
    });
}

#[test]
fn comptagline_is_rewritten_when_a_leaf_is_demoted_to_64k_pages() {
    with_compr_space(|mem, root| {
        mem.map4k_range_vram_flags_tracked(root, VA, PA, 512, 0x09, false, false)
            .unwrap();
        let pd0 = mem.find_pd0(root, VA).unwrap();
        let big = mem.demote_2m_to_64k(root, pd0, 0).unwrap();
        for i in 0..32u64 {
            assert_eq!(
                mem.rd64(big + i * 8),
                compr_pte::vram_pte(PA + i * 0x1_0000, 0x09, false, false),
                "entry {i}"
            );
        }
    });
}

#[test]
fn uncompressed_mappings_are_unchanged() {
    with_compr_space(|mem, root| {
        mem.map4k_range_vram_flags_tracked(root, VA + 0x1000, PA + 0x1000, 3, 0x06, false, false)
            .unwrap();
        mem.map4k_range_vram_flags_tracked(root, VA + 0x20_0000, PA, 512 + 16, 0x06, false, false)
            .unwrap();
        let pd0 = mem.find_pd0(root, VA).unwrap();
        let small = mem.pde_target(mem.rd64(pd0 + 8)).expect("a Small-PT");
        for i in 1..4u64 {
            assert_eq!(
                mem.rd64(small + i * 8),
                ((PA + i * 0x1000) >> 4) | 1 | (0x06u64 << 56)
            );
        }
        assert_eq!(mem.rd64(pd0 + 16), (PA >> 4) | 1 | (0x06u64 << 56));
        let big = mem.pde_target(mem.rd64(pd0 + 32)).expect("a Big-PT");
        assert_eq!(mem.rd64(big), ((PA + 0x20_0000) >> 4) | 1 | (0x06u64 << 56));
    });
}
