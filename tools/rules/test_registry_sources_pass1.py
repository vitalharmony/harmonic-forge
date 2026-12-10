#!/usr/bin/env python3
"""harmonic-forge#1572 preclose pass 1: one test class per surviving finding.

Split from `test_registry_sources.py` for the 300-line cap; it reuses that
file's scratch-manifest `Fixture`, so no operator path is ever read. The
hooks-report cases run in-process with the static wiring locations patched to
one absent file, so the fixture is clean unless the case makes it otherwise.
"""
from __future__ import annotations

import contextlib
import io
import json
import sys
import unittest
from pathlib import Path
from unittest import mock

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE))

import query_rules  # noqa: E402
import registry_sources as rs  # noqa: E402
from test_registry_sources import Fixture, entry, registry  # noqa: E402

ABSOLUTE = "No lane closes or merges on its own.\n"


def findings(stderr: str) -> list[str]:
    """Every finding line, duplicates kept: a repeat is itself a finding."""
    return [line for line in stderr.splitlines() if line.startswith("  - ")]


class Report(Fixture):
    """`--hooks-report` in-process over a scratch manifest and no static scope
    but one absent user-global file."""

    def setUp(self) -> None:
        super().setUp()
        patcher = mock.patch.object(query_rules, "_WIRING_LOCATIONS",
                                    {"user-global": self.tmp / "absent" / "settings.json"})
        patcher.start()
        self.addCleanup(patcher.stop)

    def report(self, rules: list[dict] | None = None) -> tuple[int, str]:
        out = io.StringIO()
        with contextlib.redirect_stdout(out):
            status = query_rules.hooks_report(rules or [], self.tmp)
        return status, out.getvalue()


class Membership(Report):
    """Finding 1: the hooks report and the sibling list share one membership rule."""

    def test_f1_absent_main_checkout_is_reported_absent(self) -> None:
        a = self.tmp / "a"
        self.write(entry("a", "A", a))
        lane = self.sib(self.tmp / "a-lane2")
        self.assertEqual(rs.sibling_registries(), [lane])
        self.assertIn(str(a), rs.wiring_locations())
        status, text = self.report()
        self.assertIn(f"  {a!s:<18} (settings file absent)", text.splitlines())
        self.assertEqual(status, 0, text)

    def test_f1_main_checkout_without_a_registry_still_counts(self) -> None:
        forge = self.tmp / "forge"
        (forge / ".claude").mkdir(parents=True)
        self.write(entry("forge", "F", forge))
        registry(self.tmp / "forge-lane3" / rs.FORGE_REGISTRY_RELPATH, 1, 4999, [1])
        self.assertEqual([p.name for p in rs.federation()], ["forge"])
        self.assertIn(str(forge), rs.wiring_locations())

    def test_f1_every_sibling_project_is_a_federation_member(self) -> None:
        names = ("main", "lane2", "lane3", "none")
        self.write(*(entry(n, chr(65 + i), self.tmp / n) for i, n in enumerate(names)))
        self.sib(self.tmp / "main")
        self.sib(self.tmp / "lane2-lane2")
        self.sib(self.tmp / "lane3-lane3")
        (self.tmp / "none").mkdir()
        members = {p.name for p in rs.federation()}
        self.assertEqual(members, {"main", "lane2", "lane3"})
        wired = rs.wiring_locations()
        for sibling in rs.sibling_registries():
            self.assertIn(str(sibling.parents[2]), wired)
        for name in members:
            self.assertIn(str(self.tmp / name), wired)


class OwnFindingsOnce(Fixture):
    """Finding 2 and the sticky-wicket's extra instance: an own-registry
    finding is reported once, not once per sibling, and names no sibling."""

    def test_f2_absolutes_reports_an_own_finding_once(self) -> None:
        (self.own.parent / "rules").mkdir()
        (self.own.parent / "rules" / "x.md").write_text(
            f"<!-- R-0001 -->\n{ABSOLUTE}<!-- /R-0001 -->\n", encoding="utf-8")
        self.write(entry("a", "A", self.tmp / "a"), entry("b", "B", self.tmp / "b"))
        self.sib(self.tmp / "a")
        self.sib(self.tmp / "b", [5001])
        proc = self.run_cli("check_absolutes.py", "--root", str(self.own.parent))
        self.assertEqual(proc.returncode, 1, proc.stdout + proc.stderr)
        self.assertEqual(len(findings(proc.stderr)), 1, proc.stderr)
        self.assertNotIn("(sibling:", proc.stderr)

    def test_extra_cross_registry_reports_own_band_once(self) -> None:
        registry(self.own, 1, 4999, [1, 7000])
        self.write(entry("a", "A", self.tmp / "a"), entry("b", "B", self.tmp / "b"))
        self.sib(self.tmp / "a")
        self.sib(self.tmp / "b", [5001])
        proc = self.run_cli("check_cross_registry.py")
        self.assertEqual(proc.returncode, 1, proc.stdout + proc.stderr)
        self.assertEqual(findings(proc.stderr),
                         ["  - own registry has 1 id(s) outside its band 1..4999 and "
                          "not in accepted_out_of_band: R-7000"], proc.stderr)


class OrderIndependence(Fixture):
    """Findings 4 and 5: the exit code and the full finding set do not depend
    on where a failing sibling sits in the manifest."""

    ORDERS = (("bad1", "clean"), ("clean", "bad1"), ("bad1", "bad2"))

    def layout(self, script: str) -> None:
        for name, ids in (("clean", [5000]), ("bad1", [1, 5001]), ("bad2", [2, 5002])):
            root = self.tmp / name
            self.sib(root, ids)
            if script == "check_absolutes.py" and name != "clean":
                (root / "rules").mkdir()
                (root / "rules" / "x.md").write_text(
                    f"<!-- R-{ids[1]:04d} -->\n{ABSOLUTE}<!-- /R-{ids[1]:04d} -->\n", encoding="utf-8")
        if script == "check_cross_registry.py":
            registry(self.own, 1, 4999, [1, 2])

    def run_orders(self, script: str) -> dict[tuple[str, ...], tuple[int, set[str]]]:
        self.layout(script)
        out = {}
        for order in self.ORDERS:
            self.write(*(entry(n, chr(65 + i), self.tmp / n) for i, n in enumerate(order)))
            proc = self.run_cli(script, "--root", str(self.own.parent)) \
                if script == "check_absolutes.py" else self.run_cli(script)
            out[order] = (proc.returncode, set(findings(proc.stderr)))
        return out

    def assert_independent(self, script: str) -> None:
        got = self.run_orders(script)
        for order, (status, found) in got.items():
            with self.subTest(script=script, order=order):
                self.assertEqual(status, 1, found)
                for name in order:
                    named = any(f"/{name}/" in line for line in found)
                    self.assertEqual(named, name != "clean", (name, found))
        self.assertEqual(got[self.ORDERS[0]][1], got[self.ORDERS[1]][1])
        self.assertLess(got[self.ORDERS[0]][1], got[self.ORDERS[2]][1])

    def test_f4_cross_registry_is_order_independent(self) -> None:
        self.assert_independent("check_cross_registry.py")

    def test_f5_absolutes_is_order_independent(self) -> None:
        self.assert_independent("check_absolutes.py")


class ManifestExitIsolated(Report):
    """Finding 3: on an otherwise clean fixture an unreadable manifest is the
    only reason `--hooks-report` exits 1."""

    def test_f3_clean_fixture_exits_0_and_a_bad_manifest_alone_exits_1(self) -> None:
        self.write(entry("a", "A", self.tmp / "a"))
        status, text = self.report()
        self.assertEqual(status, 0, text)
        self.manifest.write_text("[[project]\nnot toml", encoding="utf-8")
        status, text = self.report()
        self.assertIn("manifest (unreadable:", text)
        self.assertNotIn("UNBACKED", text)
        self.assertNotIn("UNMAPPED", text)
        self.assertEqual(status, 1, text)


class DerivedScopeReport(Report):
    """Finding 6: `--hooks-report` reads a hook wired only in a
    manifest-derived checkout."""

    def test_f6_hook_wired_in_a_derived_checkout_backs_its_claim(self) -> None:
        a = self.tmp / "a"
        self.write(entry("a", "A", a))
        self.sib(a)
        command = {"hooks": [{"command": "python3 tools/hooks/x.py"}]}
        (a / rs.SETTINGS_RELPATH).write_text(
            json.dumps({"hooks": {"PreToolUse": [command]}}), encoding="utf-8")
        rule = {"id": "R-0001", "file": "rules/x.md", "statement": "s",
                "hooks": [{"script": "tools/hooks/x.py"}]}
        status, text = self.report([rule])
        self.assertIn(f"  {a!s:<18} 1 script(s)", text.splitlines())
        self.assertNotIn("UNBACKED", text)
        self.assertEqual(status, 0, text)


class OwnExcludedThroughTheCli(Fixture):
    """Finding 7: run from a consuming project's own registry, neither CLI
    compares that registry with itself."""

    def test_f7_both_clis_skip_their_own_registry(self) -> None:
        a, b = self.tmp / "a", self.tmp / "b"
        self.write(entry("a", "A", a), entry("b", "B", b))
        own = self.sib(a)
        self.sib(b, [5001])
        (a / "rules").mkdir()
        (a / "rules" / "x.md").write_text(f"<!-- R-5000 -->\n{ABSOLUTE}<!-- /R-5000 -->\n",
                                          encoding="utf-8")
        self.own = own
        proc = self.run_cli("check_cross_registry.py")
        self.assertEqual(proc.returncode, 0, proc.stdout + proc.stderr)
        self.assertNotIn(f"(sibling: {own})", proc.stdout)
        proc = self.run_cli("check_absolutes.py", "--root", str(a))
        self.assertEqual(proc.returncode, 1, proc.stdout + proc.stderr)
        self.assertEqual(len(findings(proc.stderr)), 1, proc.stderr)
        self.assertNotIn(str(own), proc.stderr)


class ManifestValidation(Report):
    """Findings 8 and 9: every malformed manifest is a `ManifestError`, so the
    checks exit 2 and the hooks report names it, never a traceback or a skip."""

    def assert_refused(self) -> None:
        with self.assertRaises(rs.ManifestError):
            rs.sibling_registries()
        for script in ("check_cross_registry.py", "check_absolutes.py"):
            proc = self.run_cli(script)
            self.assertEqual(proc.returncode, 2, script + proc.stdout + proc.stderr)
            self.assertIn("cannot derive", proc.stderr)
            self.assertNotIn("Traceback", proc.stderr)
        status, text = self.report()
        self.assertIn("manifest (unreadable:", text)
        self.assertEqual(status, 1, text)

    def test_f8_invalid_utf8(self) -> None:
        self.manifest.write_bytes(entry("a", "A", self.tmp / "a").encode() + b'# \xff\xfe\n')
        self.assert_refused()

    def test_f8_numeric_path(self) -> None:
        self.write(entry("a", "A", self.tmp / "a").replace(f'path = "{self.tmp / "a"}"', "path = 5"))
        self.assert_refused()

    def test_f9_blank_path(self) -> None:
        self.write(entry("a", "A", self.tmp / "a").replace(f'path = "{self.tmp / "a"}"', 'path = ""'))
        self.assert_refused()


if __name__ == "__main__":
    unittest.main()
