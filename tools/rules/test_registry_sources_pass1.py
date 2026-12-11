#!/usr/bin/env python3
"""harmonic-forge#1572 preclose passes 1 and 2: one test class per surviving
finding, plus T1-T5 from the pass-2 sticky-wicket PATCH.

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
    """Finding 1 and T5: every onboarded checkout is in the hooks report,
    whatever registry it holds, absent ones reported absent."""

    def test_f1_absent_main_checkout_is_reported_absent(self) -> None:
        a = self.tmp / "a"
        self.write(entry("a", "A", a))
        lane = self.sib(self.tmp / "a-lane2")
        self.assertEqual(rs.sibling_registries(), [lane])
        self.assertIn(str(a), rs.wiring_locations())
        status, text = self.report()
        self.assertIn(f"  {a!s:<18} (settings file absent)", text.splitlines())
        self.assertEqual(status, 0, text)

    def test_t5_project_without_a_registry_is_wired_and_reported(self) -> None:
        """T5, cut B: wiring does not depend on holding a rule registry."""
        a, b = self.tmp / "a", self.tmp / "b"
        self.write(entry("a", "A", a), entry("b", "B", b))
        (a / ".claude").mkdir(parents=True)
        command = {"hooks": [{"command": "python3 tools/hooks/x.py"}]}
        (a / rs.SETTINGS_RELPATH).write_text(
            json.dumps({"hooks": {"PreToolUse": [command]}}), encoding="utf-8")
        rule = {"id": "R-0001", "file": "rules/x.md", "statement": "s",
                "hooks": [{"script": "tools/hooks/x.py"}]}
        self.assertEqual(rs.sibling_registries(), [])
        status, text = self.report([rule])
        self.assertIn(f"  {a!s:<18} 1 script(s)", text.splitlines())
        self.assertIn(f"  {b!s:<18} (settings file absent)", text.splitlines())
        self.assertEqual(status, 0, text)

    def test_every_sibling_registry_project_is_wired(self) -> None:
        """Subset, cut B: the project behind every sibling registry has its
        roots in the wiring locations."""
        names = ("main", "lane2", "lane3", "none")
        self.write(*(entry(n, chr(65 + i), self.tmp / n) for i, n in enumerate(names)))
        self.sib(self.tmp / "main")
        self.sib(self.tmp / "lane2-lane2")
        self.sib(self.tmp / "lane3-lane3")
        (self.tmp / "none").mkdir()
        siblings = rs.sibling_registries()
        self.assertEqual(len(siblings), 3)
        wired = rs.wiring_locations()
        for sibling in siblings:
            self.assertIn(str(sibling.parents[2]), wired)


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

    def test_t3_worktree_dir_that_is_not_a_string(self) -> None:
        path = f'path = "{self.tmp / "a"}"'
        for value in ("5", "false"):
            with self.subTest(worktree_dir=value):
                self.write(entry("a", "A", self.tmp / "a").replace(
                    path, f"{path}\nworktree_dir = {value}"))
                self.assert_refused()

    def test_t3_unknown_home_in_path(self) -> None:
        self.write(entry("a", "A", self.tmp / "a").replace(
            f'path = "{self.tmp / "a"}"', 'path = "~forge-1572-nosuchuser/x"'))
        self.assert_refused()


class SiblingExceptedByOwn(Fixture):
    """T1, pass-2 finding 4: a sibling rule whose `excepted_by` names an own
    rule, the live HRSE2 R-0300/R-0317 to forge R-0351/R-0415 shape, is clean."""

    def test_t1_sibling_rule_excepted_by_an_own_rule(self) -> None:
        self.own.write_text('band_min = 1\nband_max = 4999\n\n[[rule]]\nid = "R-0001"\n'
                            'file = "rules/x.md"\nstatement = "s"\nexception_to = ["R-5000"]\n',
                            encoding="utf-8")
        b = self.tmp / "b"
        self.write(entry("b", "B", b))
        self.sib(b).write_text('band_min = 5000\nband_max = 9999\n\n[[rule]]\nid = "R-5000"\n'
                               'file = "rules/x.md"\nstatement = "s"\nexcepted_by = "R-0001"\n',
                               encoding="utf-8")
        (b / "rules").mkdir()
        (b / "rules" / "x.md").write_text(f"<!-- R-5000 -->\n{ABSOLUTE}<!-- /R-5000 -->\n",
                                          encoding="utf-8")
        proc = self.run_cli("check_absolutes.py", "--root", str(self.own.parent))
        self.assertEqual(proc.returncode, 0, proc.stdout + proc.stderr)
        self.assertIn("check_absolutes: clean.", proc.stdout)


class RelativeOwnRegistry(Fixture):
    """T2, pass-2 finding 5: a relative `--registry` that the manifest also
    lists is still excluded, so it is never compared with itself."""

    def test_t2_relative_own_registry_is_skipped_not_self_compared(self) -> None:
        a = self.tmp / "a"
        self.write(entry("a", "A", a))
        self.sib(a)
        relative = ("--registry", str(rs.REGISTRY_RELPATH))
        for script, extra in (("check_cross_registry.py", ()),
                              ("check_absolutes.py", ("--root", "."))):
            proc = self.run_cli(script, *relative, *extra, cwd=a)
            self.assertEqual(proc.returncode, 0, script + proc.stdout + proc.stderr)
            self.assertIn("SKIPPED", proc.stdout, script)


class OneSiblingOnly(Fixture):
    """T4, sticky-wicket cut A: two consuming projects are refused by both
    CLIs, naming both paths, with the same output in either manifest order."""

    def test_t4_two_consuming_projects_exit_2_in_either_order(self) -> None:
        a, b = self.tmp / "a", self.tmp / "b"
        paths = (str(self.sib(a)), str(self.sib(b, [5001])))
        outputs = []
        for order in ((("a", "A", a), ("b", "B", b)), (("b", "A", b), ("a", "B", a))):
            self.write(*(entry(*e) for e in order))
            for script in ("check_cross_registry.py", "check_absolutes.py"):
                proc = self.run_cli(script)
                self.assertEqual(proc.returncode, 2, script + proc.stdout + proc.stderr)
                for path in paths:
                    self.assertIn(path, proc.stderr, script)
                self.assertIn("--sibling", proc.stderr, script)
                outputs.append(proc.stdout + proc.stderr)
        self.assertEqual(outputs[:2], outputs[2:])


if __name__ == "__main__":
    unittest.main()
