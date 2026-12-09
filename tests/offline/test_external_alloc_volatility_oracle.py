#!/usr/bin/env python3
"""Offline tests for tools/check_external_alloc_volatility_binary.py and its committed report."""
from __future__ import annotations

import ast
import json
import pathlib
import unittest

ROOT = pathlib.Path(__file__).resolve().parents[2]
SCRIPT = ROOT / "tools/check_external_alloc_volatility_binary.py"
REPORT = ROOT / "reports/external-alloc-volatility-oracle.json"


def _rules():
    tree = ast.parse(SCRIPT.read_text(), filename=str(SCRIPT))
    keep = [n for n in tree.body
            if (isinstance(n, ast.FunctionDef) and n.name in ("open_source", "nvdriver"))
            or (isinstance(n, ast.Assign) and isinstance(n.value, (ast.Constant, ast.Tuple, ast.Set)))]
    ns: dict = {}
    exec(compile(ast.fix_missing_locations(ast.Module(body=keep, type_ignores=[])), str(SCRIPT), "exec"), ns)
    return ns


class ExternalAllocVolatilityOracleTests(unittest.TestCase):
    def test_no_elidable_asserts_and_check_wired(self) -> None:
        tree = ast.parse(SCRIPT.read_text())
        self.assertEqual([n.lineno for n in ast.walk(tree) if isinstance(n, ast.Assert)], [])
        self.assertIn('"--check" in sys.argv', SCRIPT.read_text())

    def test_nvdriver_rule_matches_open_source_for_tracked_non_peer_inputs(self) -> None:
        r = _rules()
        for caching in (r["DEFAULT"], r["FORCE_UNCACHED"], r["FORCE_CACHED"]):
            for gpu_cache in (r["CACHED"], r["UNCACHED"]):
                want = r["open_source"](caching, r["SYS_COH"], gpu_cache, r["CACHED"], False, False)
                self.assertEqual(r["nvdriver"](caching, r["SYS_COH"], gpu_cache), want)
            want = r["open_source"](caching, r["VIDEO"], r["CACHED"], r["CACHED"], False, False)
            self.assertEqual(r["nvdriver"](caching, r["VIDEO"], r["CACHED"]), want)

    def test_committed_report_passes_and_covers_every_selector(self) -> None:
        report = json.loads(REPORT.read_text())
        self.assertTrue(report["passed"])
        self.assertEqual(report["binary_sha256"],
                         "5269a23ffba19a17fe16f076463e7ad4151254659441d1711bee6c6221ff6f4b")
        rows = {row["case"]: row for row in report["cases"]}
        for row in rows.values():
            self.assertTrue(row["matches_open_source"], row["case"])
            self.assertTrue(row["selector_ok"], row["case"])
        self.assertEqual(rows["sysmem_default_gpu_cacheable"]["memdesc_reads"], ["+0x74"])
        self.assertFalse(rows["sysmem_default_gpu_cacheable"]["vol"])
        self.assertEqual(rows["peer_default_p2p_uncached"]["memdesc_reads"][-1], "+0x78")
        self.assertTrue(rows["indirect_peer_default"]["via_p2p_getter"])
        self.assertTrue(rows["bar1_p2p_default"]["via_p2p_getter"])
        self.assertEqual([c for c, row in rows.items() if row.get("known_gap")], ["vidmem_default_uncached"])


if __name__ == "__main__":
    unittest.main()
