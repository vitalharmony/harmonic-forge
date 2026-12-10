#!/usr/bin/env python3
"""harmonic-forge#1572: the registry checks and `query_rules` derive the sibling
registries and the hook-wiring settings files from `projects.toml`.

Every case builds a scratch `projects.toml` with checkouts under a temp dir and
points `FORGE_PROJECTS_MANIFEST` (or `manifest_file`) at it. Subprocess cases
also point `HOME` at the temp dir, so no operator path is ever read. The TC
numbers are the handoff's.
"""
from __future__ import annotations

import os
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE))

import check_cross_registry as cross  # noqa: E402
import hardcode_scan  # noqa: E402
import query_rules  # noqa: E402
import registry_sources as rs  # noqa: E402

PROTOCOL = """
[project.protocol]
worktree_name = "{checkout}-lane{lane}"
l1_post_task = "l1-post"
lane_comment_task = "lane-comment"
gate_checkout_task = "gate-checkout"
lane3_begin_task = "lane3-begin"
lane3_end_task = "lane3-end"
runs_lane3 = true
gate_task = "check"
"""


def entry(name: str, prefix: str, path: Path, onboarded: bool = True) -> str:
    body = f'[[project]]\nname = "{name}"\nprefix = "{prefix}"\npath = "{path}"\n'
    if onboarded:
        body += (f'repo = "acme/{name}"\naccount = "acme"\nworkspace = "w"\n'
                 f"onboarded = true\n{PROTOCOL}")
    return body + "\n"


def registry(path: Path, low: int, high: int, ids: list[int]) -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    rows = "".join(f'\n[[rule]]\nid = "R-{i:04d}"\nfile = "rules/x.md"\nstatement = "s"\n'
                   f'hooks = [{{ script = "x.py" }}]\n' for i in ids)
    path.write_text(f"band_min = {low}\nband_max = {high}\n{rows}", encoding="utf-8")
    return path


class Fixture(unittest.TestCase):
    def setUp(self) -> None:
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.tmp = Path(tmp.name).resolve()
        self.manifest = self.tmp / "projects.toml"
        self.own = registry(self.tmp / "forge-own" / "registry.toml", 1, 4999, [1])
        env = mock.patch.dict(os.environ, {"FORGE_PROJECTS_MANIFEST": str(self.manifest)})
        env.start()
        self.addCleanup(env.stop)

    def write(self, *entries: str) -> None:
        self.manifest.write_text("".join(entries), encoding="utf-8")

    def sib(self, root: Path, ids: list[int] | None = None) -> Path:
        return registry(root / rs.REGISTRY_RELPATH, 5000, 9999, ids or [5000])

    def run_cli(self, script: str, *args: str, cwd: Path | None = None) -> subprocess.CompletedProcess:
        env = {**os.environ, "HOME": str(self.tmp)}
        return subprocess.run([sys.executable, str(HERE / script), "--registry", str(self.own), *args],
                              capture_output=True, text=True, env=env, cwd=cwd, timeout=60)


class SiblingSelection(Fixture):
    def test_tc1_order_onboarded_and_lane_fallback(self) -> None:
        a, b, c = self.tmp / "a", self.tmp / "b", self.tmp / "c"
        self.write(entry("a", "A", a), entry("b", "B", b), entry("c", "C", c, onboarded=False))
        main = self.sib(a)
        self.sib(self.tmp / "a-lane2")
        self.sib(c)
        self.assertEqual(rs.sibling_registries(), [main])
        self.assertEqual(cross.find_siblings(None), [main])
        main.unlink()
        self.assertEqual(rs.sibling_registries(), [self.tmp / "a-lane2" / rs.REGISTRY_RELPATH])

    def test_own_registry_is_never_its_own_sibling(self) -> None:
        a = self.tmp / "a"
        self.write(entry("a", "A", a))
        self.assertEqual(cross.find_siblings(None, self.sib(a)), [])

    def test_tc2_every_sibling_is_compared(self) -> None:
        clean, bad1, bad2 = self.tmp / "clean", self.tmp / "bad1", self.tmp / "bad2"
        self.write(entry("clean", "A", clean), entry("bad1", "B", bad1), entry("bad2", "C", bad2))
        p0 = self.sib(clean)
        p1, p2 = self.sib(bad1, [1, 5000]), self.sib(bad2, [1, 5001])
        proc = self.run_cli("check_cross_registry.py")
        self.assertEqual(proc.returncode, 1, proc.stdout + proc.stderr)
        self.assertIn(str(p1), proc.stderr)
        self.assertIn(str(p2), proc.stderr)
        self.assertNotIn(str(p0), proc.stderr)
        self.write(entry("clean", "A", clean), entry("bad1", "B", bad1))
        proc = self.run_cli("check_cross_registry.py")
        self.assertEqual(proc.returncode, 1, proc.stdout + proc.stderr)

    def test_tc2_absolutes_reads_every_sibling_against_its_own_root(self) -> None:
        a, b = self.tmp / "a", self.tmp / "b"
        self.write(entry("a", "A", a), entry("b", "B", b))
        self.sib(a)
        self.sib(b)
        (b / "rules").mkdir()
        (b / "rules" / "x.md").write_text(
            "<!-- R-5000 -->\nNo lane closes or merges on its own.\n<!-- /R-5000 -->\n",
            encoding="utf-8")
        proc = self.run_cli("check_absolutes.py", "--root", str(self.tmp / "forge-own"))
        self.assertEqual(proc.returncode, 1, proc.stdout + proc.stderr)
        self.assertIn("R-5000", proc.stderr)


class Skip(Fixture):
    def test_tc3_no_registry_anywhere_is_skipped_not_clean(self) -> None:
        self.write(entry("a", "A", self.tmp / "a"))
        for script in ("check_cross_registry.py", "check_absolutes.py"):
            proc = self.run_cli(script)
            self.assertEqual(proc.returncode, 0, proc.stderr)
            self.assertIn("SKIPPED", proc.stdout)
            self.assertIn("not a pass", proc.stdout)
            self.assertNotIn("clean", proc.stdout)

    def test_tc3_explicit_missing_sibling_keeps_todays_codes(self) -> None:
        self.write(entry("a", "A", self.tmp / "a"))
        missing = str(self.tmp / "nope.toml")
        self.assertEqual(self.run_cli("check_cross_registry.py", "--sibling", missing).returncode, 0)
        self.assertEqual(self.run_cli("check_absolutes.py", "--sibling", missing).returncode, 2)

    def test_sibling_root_without_sibling_is_refused(self) -> None:
        self.write(entry("a", "A", self.tmp / "a"))
        proc = self.run_cli("check_absolutes.py", "--sibling-root", str(self.tmp))
        self.assertEqual(proc.returncode, 2, proc.stdout)


class NoOverlay(Fixture):
    def test_tc4_an_overlay_only_repo_is_never_a_sibling(self) -> None:
        app = self.tmp / "app"
        git = ["git", "-c", "user.name=t", "-c", "user.email=t@example.invalid"]
        subprocess.run([*git, "init", "-q", str(app)], check=True, capture_output=True)
        subprocess.run([*git, "-C", str(app), "remote", "add", "origin",
                        "https://github.com/acme/app.git"], check=True, capture_output=True)
        (app / ".claude").mkdir()
        (app / ".claude" / "forge.toml").write_text(
            '[project]\nname = "app"\nprefix = "Z"\nrepo = "acme/app"\naccount = "acme"\n'
            'workspace = "w"\nonboarded = true\n' + PROTOCOL, encoding="utf-8")
        self.sib(app)
        self.write(entry("a", "A", self.tmp / "a"))
        self.addCleanup(os.chdir, os.getcwd())
        os.chdir(app)
        self.assertEqual(rs.sibling_registries(), [])
        self.assertEqual(rs.wiring_locations(), {})
        self.assertIn("SKIPPED", self.run_cli("check_cross_registry.py", cwd=app).stdout)

    def test_tc4_r1_grep_never_lists_these_files(self) -> None:
        found = subprocess.run(
            ["git", "grep", "-l", "-E", "manifest_overlay|path_project|project_for_checkout", "--",
             "tools/**/*.py", "skills/**/*.py", ":!**/test_*"],
            cwd=HERE.parents[1], capture_output=True, text=True, check=False).stdout.split()
        for name in ("registry_sources.py", "check_cross_registry.py", "check_absolutes.py",
                     "query_rules.py"):
            self.assertNotIn(f"tools/rules/{name}", found)
            self.assertNotRegex((HERE / name).read_text(encoding="utf-8"),
                                "manifest_overlay|manifest_identity|path_project|project_for_checkout")


class Wiring(Fixture):
    def test_tc5_federation_settings_keyed_by_resolved_root(self) -> None:
        dot, forge, other = self.tmp / "dot", self.tmp / "forge", self.tmp / "other"
        self.write(entry("dot", "A", dot), entry("forge", "B", forge), entry("other", "C", other))
        self.sib(dot)
        registry(forge / rs.FORGE_REGISTRY_RELPATH, 1, 4999, [1])
        other.mkdir()
        got = rs.wiring_locations()
        roots = [dot, self.tmp / "dot-lane2", self.tmp / "dot-lane3",
                 forge, self.tmp / "forge-lane2", self.tmp / "forge-lane3"]
        self.assertEqual(got, {str(r): r / ".claude" / "settings.json" for r in roots})
        locations, error = query_rules.wiring_locations()
        self.assertIsNone(error)
        self.assertEqual(list(locations)[0], "user-global")
        self.assertEqual(list(locations)[1:7], [str(r) for r in roots])
        self.assertEqual(list(locations)[7:], list(query_rules._WIRING_LOCATIONS)[1:])

    def test_tc5_two_checkouts_sharing_a_name_both_appear(self) -> None:
        one, two = self.tmp / "x" / "same", self.tmp / "y" / "same"
        self.write(entry("one", "A", one), entry("two", "B", two))
        self.sib(one)
        self.sib(two)
        got = rs.wiring_locations()
        self.assertIn(one / ".claude" / "settings.json", got.values())
        self.assertIn(two / ".claude" / "settings.json", got.values())
        self.assertEqual(len(got), 6)


class ManifestFailure(Fixture):
    def setUp(self) -> None:
        super().setUp()
        self.manifest.write_text("[[project]\nnot toml", encoding="utf-8")

    def query(self, *args: str) -> subprocess.CompletedProcess:
        return self.run_cli("query_rules.py", "--root", str(self.tmp), *args)

    def test_tc6_query_modes_survive_and_hooks_report_names_it(self) -> None:
        self.assertEqual(self.query("--id", "R-0001").returncode, 0)
        proc = self.query("--hooks-report")
        self.assertIn("manifest (unreadable:", proc.stdout)
        self.assertEqual(proc.returncode, 1)

    def test_tc6_derived_registry_checks_fail_loudly(self) -> None:
        for script in ("check_cross_registry.py", "check_absolutes.py"):
            proc = self.run_cli(script)
            self.assertEqual(proc.returncode, 2, script + proc.stdout)
            self.assertIn("cannot derive", proc.stderr)

    def test_explicit_sibling_never_reads_the_manifest(self) -> None:
        """Pitch revision 2: hrse's CI names its sibling, so a fault in this
        manifest must not turn it red."""
        sibling = self.sib(self.tmp / "s")
        for script, extra in (("check_cross_registry.py", []),
                              ("check_absolutes.py", ["--root", str(self.tmp / "forge-own")])):
            proc = self.run_cli(script, "--sibling", str(sibling), *extra)
            self.assertEqual(proc.returncode, 0, script + proc.stdout + proc.stderr)
            self.assertIn("clean", proc.stdout)


class HardcodeRows(unittest.TestCase):
    FILES = ("check_absolutes.py", "check_cross_registry.py", "query_rules.py", "registry_sources.py")

    def test_ac1_no_hardcode_in_the_derived_files(self) -> None:
        rules = hardcode_scan.compile_rules(None)
        for name in self.FILES:
            lines = hardcode_scan.code_lines((HERE / name).read_text(encoding="utf-8"), "python")
            hits = [(r, t) for t in map(hardcode_scan.normalize, lines) if t
                    for r, rx in rules if rx.search(t)]
            self.assertEqual(hits, [], name)

    def test_ac1_baseline_holds_no_row_for_them(self) -> None:
        base = hardcode_scan.read_baseline(HERE.parents[1] / hardcode_scan.BASELINE)
        self.assertEqual([k for k in base if k[1] in {f"tools/rules/{n}" for n in self.FILES}], [])


if __name__ == "__main__":
    unittest.main()
