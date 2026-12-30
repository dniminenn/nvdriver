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

/// What the 64 KiB entries of the slot at `va` map: the kind of each, `None` for an entry that maps nothing.
fn kinds_64k(mem: &Ga10xMem, root: u64, va: u64) -> std::vec::Vec<Option<u8>> {
    (0..32u64)
        .map(|i| mem.leaf_kind(root, va + i * 0x1_0000))
        .collect()
}

#[test]
fn unmap_clears_whole_pages_and_refuses_to_split_a_compressible_leaf() {
    with_compr_space(|mem, root| {
        mem.map4k_range_vram_flags_tracked(root, VA, PA, 512, 0x09, false, false)
            .unwrap();
        let pd0 = mem.find_pd0(root, VA).unwrap();
        let leaf = mem.rd64(pd0);
        // a range that begins or ends inside a 64 KiB page of the 2 MiB leaf would need 4 KiB compressible entries
        for (va, pages) in [(VA, 8), (VA + 0x8000, 8), (VA + 0x1_0000, 24)] {
            assert_eq!(mem.unmap4k_range_opt(root, va, pages, false), Err(EINVAL));
            assert_eq!(mem.rd64(pd0), leaf, "{va:#x} {pages}");
            assert_eq!(mem.rd64(pd0 + 8), 0, "no 4 KiB table");
        }
        // whole 64 KiB pages split the leaf into 64 KiB entries; the rest keep address and comptagline
        assert_eq!(
            mem.unmap4k_range_opt(root, VA + 0x1_0000, 32, false),
            Ok(())
        );
        let low = mem.rd64(pd0);
        assert_eq!(low & 1, 0);
        let big = mem.pde_target(low).expect("a Big-PT");
        for i in 0..32u64 {
            let want = if (1..3).contains(&i) {
                0
            } else {
                compr_pte::vram_pte(PA + i * 0x1_0000, 0x09, false, false)
            };
            assert_eq!(mem.rd64(big + i * 8), want, "entry {i}");
        }
        assert_eq!(mem.rd64(pd0 + 8), 0, "no 4 KiB table");
        assert_eq!(mem.unmap4k_range_opt(root, VA, 512, false), Ok(()));
        assert_eq!(kinds_64k(mem, root, VA), [None; 32]);

        // a range that ends inside the leaf splits it before anything is cleared
        mem.map4k_range_vram_flags_tracked(root, VA, PA, 1024, 0x09, false, false)
            .unwrap();
        assert_eq!(mem.unmap4k_range_opt(root, VA, 512 + 16, false), Ok(()));
        assert_eq!(mem.leaf_kind(root, VA), None);
        let mut rest = [Some(0x09); 32];
        rest[0] = None;
        assert_eq!(kinds_64k(mem, root, VA + 0x20_0000), rest);
        assert_eq!(
            mem.unmap4k_range_opt(root, VA + 0x21_0000, 512 - 16, false),
            Ok(())
        );

        // a sparse range gets its sparse entries back
        let va = VA + 0x20_0000;
        mem.map4k_range_vram_flags_tracked(root, va, PA, 512, 0x09, false, false)
            .unwrap();
        assert_eq!(mem.unmap4k_range_opt(root, va, 16, true), Ok(()));
        let big = mem.pde_target(mem.rd64(pd0 + 16)).expect("a Big-PT");
        assert_eq!(mem.rd64(big), SPARSE_PTE);
        assert_eq!(
            mem.rd64(big + 8),
            compr_pte::vram_pte(PA + 0x1_0000, 0x09, false, false)
        );
        assert_eq!(mem.unmap4k_range_opt(root, va, 512, false), Ok(()));

        // an exhausted allocator leaves the leaf whole, at the start of a range and at its end
        let va = VA + 0x40_0000;
        mem.map4k_range_vram_flags_tracked(root, va, PA, 512, 0x09, false, false)
            .unwrap();
        let leaf = mem.rd64(pd0 + 32);
        let taken = exhaust(mem);
        assert_eq!(mem.unmap4k_range_opt(root, va, 16, false), Err(ENOMEM));
        assert_eq!(
            mem.unmap4k_range_opt(root, va + 0x1f_0000, 16, false),
            Err(ENOMEM)
        );
        assert_eq!(mem.rd64(pd0 + 32), leaf);
        give_back(mem, taken);
        assert_eq!(mem.unmap4k_range_opt(root, va, 512, false), Ok(()));
        assert_eq!(mem.leaf_kind(root, va), None);

        // a refused end leaves the whole leaves before it mapped, and a refused start those after it
        let va = VA + 0x60_0000;
        mem.map4k_range_vram_flags_tracked(root, va, PA, 1024, 0x09, false, false)
            .unwrap();
        let leaves = (mem.rd64(pd0 + 48), mem.rd64(pd0 + 64));
        for (start, pages) in [(va, 512 + 8), (va + 0x8000, 1024 - 8)] {
            assert_eq!(
                mem.unmap4k_range_opt(root, start, pages, false),
                Err(EINVAL)
            );
            assert_eq!((mem.rd64(pd0 + 48), mem.rd64(pd0 + 64)), leaves);
            assert_eq!(
                (mem.rd64(pd0 + 56), mem.rd64(pd0 + 72)),
                (0, 0),
                "no 4 KiB table"
            );
        }
        assert_eq!(mem.unmap4k_range_opt(root, va, 1024, false), Ok(()));
        assert_eq!(mem.leaf_kind(root, va), None);
        assert_eq!(mem.leaf_kind(root, va + 0x20_0000), None);

        // 64 KiB entries unmap one by one
        mem.map4k_range_vram_flags_tracked(root, VA, PA, 32, 0x08, false, false)
            .unwrap();
        let big = mem.pde_target(mem.rd64(pd0)).expect("a Big-PT");
        assert_eq!(mem.unmap4k_range_opt(root, VA, 16, false), Ok(()));
        assert_eq!(mem.rd64(big), 0);
        let second = mem.rd64(big + 8);
        assert_eq!(
            second,
            compr_pte::vram_pte(PA + 0x1_0000, 0x08, false, false)
        );
        // half of a 64 KiB entry cannot be unmapped, and no 4 KiB table is made for it
        for va in [VA + 0x1_0000, VA + 0x1_8000] {
            assert_eq!(mem.unmap4k_range_opt(root, va, 8, false), Err(EINVAL));
            assert_eq!(mem.rd64(big + 8), second);
            assert_eq!(mem.rd64(pd0 + 8), 0, "no 4 KiB table");
        }
        // nor can a range that ends in the middle of one: the entry before it stays
        mem.map4k_range_vram_flags_tracked(root, VA, PA, 16, 0x08, false, false)
            .unwrap();
        let first = mem.rd64(big);
        assert_eq!(mem.unmap4k_range_opt(root, VA, 16 + 8, false), Err(EINVAL));
        assert_eq!((mem.rd64(big), mem.rd64(big + 8)), (first, second));
    });
}

#[test]
fn leaf_kind_is_the_kind_in_the_entry_at_each_page_size() {
    with_compr_space(|mem, root| {
        assert_eq!(mem.leaf_kind(root, VA), None);
        // 2 MiB leaf, 64 KiB entries, and 4 KiB entries next to a 64 KiB entry
        mem.map4k_range_vram_flags_tracked(root, VA, PA, 512, 0x09, false, false)
            .unwrap();
        mem.map4k_range_vram_flags_tracked(
            root,
            VA + 0x20_0000,
            PA + 0x20_0000,
            32,
            0x08,
            false,
            false,
        )
        .unwrap();
        mem.map4k_range_vram_flags_tracked(
            root,
            VA + 0x24_1000,
            0x5000_1000,
            2,
            0x06,
            false,
            false,
        )
        .unwrap();
        for (off, kind) in [
            (0, Some(0x09)),
            (0x1f_f000, Some(0x09)),
            (0x20_0000, Some(0x08)),
            (0x21_f000, Some(0x08)),
            (0x22_0000, None),
            (0x24_0000, None),
            (0x24_1000, Some(0x06)),
            (0x24_3000, None),
            (0x40_0000, None),
        ] {
            assert_eq!(mem.leaf_kind(root, VA + off), kind, "{off:#x}");
        }
        // an uncompressed view of compressible memory, as a kind override maps it, is not compressible
        mem.unmap4k_range_opt(root, VA + 0x24_1000, 1, false)
            .unwrap();
        assert_eq!(mem.leaf_kind(root, VA + 0x24_1000), None);
        assert_eq!(mem.leaf_kind(root, VA + 0x24_2000), Some(0x06));
        mem.unmap4k_range_opt(root, VA, 16, true).unwrap();
        assert_eq!(mem.leaf_kind(root, VA), None);
        assert_eq!(mem.leaf_kind(root, VA + 0x1_0000), Some(0x09));
        // MMU v3 entries have no comptagline, so nothing there is kept whole
        mem.v3 = true;
        assert_eq!(mem.leaf_kind(root, VA + 0x1_0000), None);
        mem.v3 = false;
    });
}
