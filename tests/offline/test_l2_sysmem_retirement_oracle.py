#!/usr/bin/env python3
"""Offline tests for tools/check_l2_sysmem_retirement_binary.py and its committed report."""
from __future__ import annotations

import ast
import json
import pathlib
import re
import unittest

ROOT = pathlib.Path(__file__).resolve().parents[2]
SCRIPT = ROOT / "tools/check_l2_sysmem_retirement_binary.py"
REPORT = ROOT / "reports/l2-sysmem-retirement-oracle.json"
UFLUSH = ROOT / "src/nvidia/src/mmu/uflush.rs"


class L2SysmemRetirementOracleTests(unittest.TestCase):
    def test_no_elidable_asserts_and_check_wired(self) -> None:
        tree = ast.parse(SCRIPT.read_text())
        self.assertEqual([n.lineno for n in ast.walk(tree) if isinstance(n, ast.Assert)], [])
        self.assertIn('"--check" in sys.argv', SCRIPT.read_text())

    def test_model_registers_are_the_rust_ones(self) -> None:
        rust = UFLUSH.read_text()
        self.assertRegex(rust, r"pub const L2_FLUSH_DIRTY: u32 = 0x7_0010;")
        self.assertRegex(rust, r"pub const VF_L2_SYSMEM_INVALIDATE: u32 = 0xb8_0000 \+ 0xf00;")
        script = SCRIPT.read_text()
        self.assertTrue(re.search(r"FLUSH_DIRTY, PF_VF_OFFSET = 0x70010, 0xB80000", script))

    def test_committed_report_passes(self) -> None:
        report = json.loads(REPORT.read_text())
        self.assertTrue(report["passed"])
        self.assertEqual(report["binary_sha256"],
                         "5269a23ffba19a17fe16f076463e7ad4151254659441d1711bee6c6221ff6f4b")
        self.assertEqual(report["executed"], ["_nv041575rm", "_nv041588rm", "_nv041704rm", "_nv041674rm"])
        rows = {row["case"]: row for row in report["cases"]}
        for name in ("invalidate_idle", "evict_idle", "memdesc_sysmem_resolves_target", "busy_then_idle",
                     "vf_invalidate_timeout"):
            self.assertTrue(rows[name]["matches"], name)
            self.assertNotIn("stricter", rows[name])
        # INVALIDATE of system memory is an evict: dirty flush, then the VF-window invalidate
        self.assertEqual(rows["invalidate_idle"]["original_writes"], ["0x70010", "0xb80f00"])
        self.assertEqual(rows["invalidate_idle"]["original_events"][:2], [["sysmembar"], ["set-timeout"]])
        self.assertEqual(rows["vf_invalidate_timeout"]["original_status"], 0x65)
        self.assertEqual(rows["vf_invalidate_timeout"]["nvdriver_result"], "timeout 0xb80f00")
        self.assertEqual(rows["writeback_only_flushes_dirty"]["original_writes"], ["0x70010"])
        self.assertEqual(rows["vf_window_follows_virtual_reg_offset"]["original_writes"], ["0x70010", "0x30f00"])

    def test_every_deviation_is_nvdriver_keeping_pages_the_original_would_free(self) -> None:
        rows = {row["case"]: row for row in json.loads(REPORT.read_text())["cases"]}
        stricter = {name for name, row in rows.items() if "stricter" in row}
        self.assertEqual(stricter, {"dirty_flush_timeout", "gpu_lost", "dirty_flush_pri_error", "vf_invalidate_pri_error"})
        for name in stricter:
            self.assertEqual(rows[name]["original_status"], 0, name)
            self.assertNotEqual(rows[name]["nvdriver_result"], "ok", name)
            self.assertTrue(rows[name]["matches"], name)


if __name__ == "__main__":
    unittest.main()
