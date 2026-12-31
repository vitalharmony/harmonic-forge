"""Tests for the memory-store lint and its SessionStart delivery (harmonic-forge#494).

The numeric assertions pin to a fixture, never to the live store. The live store
is grown by the harness, so a live-pinned count is one that changes without any
commit — a test that fails on somebody else's memory write proves nothing about
this code.

**AC6 IS PINNED TO `testdata/conventions/`, A SYNTHETIC FIXTURE.** The issue as
filed named `testdata/store_d494c39/`, a frozen copy of the operator's real
memory store. That copy is not here and must never be: `harmonic-forge` is a
PUBLIC repository, and the store holds a file documenting a live Keycloak test
credential alongside investor context, resume canon, customer-naming rules and
tenant priorities. Committing it would be its first publication, and a public
push is not reversible in practice.

`testdata/conventions/` reproduces every structural condition AC6 exists to pin
— one orphan, both naming conventions resolving including the shortened-`name:`
shape, one issue reference — with no operator content, giving AC6's numbers
(1 orphan / 0 dead links / 0 broken refs) without its provenance. It is also the
better fixture on the merits: a frozen real snapshot would drift the moment the
live store is next edited, and a private-repo copy would make this suite pass
vacuously in a public-only checkout.

Amended by Lane 1 on 2026-09-06 (harmonic-forge#494, "L1 — Question 1 decided"),
which ratified dropping the frozen copy rather than relocating or redacting it.
"""
from __future__ import annotations

import json
import os
import shutil
import subprocess
import sys
import tempfile
import datetime
import unittest
import unittest.mock
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))

import memory_lint as lint
import memory_promotion as promotion
import session_start_summary as summary

HERE = Path(__file__).resolve().parent
TESTDATA = HERE / "testdata"
CONVENTIONS = TESTDATA / "conventions"
CLEAN = TESTDATA / "clean"
DIRTY = TESTDATA / "dirty"
AGING = TESTDATA / "aging"
FORGE_ROOT = HERE.parent.parent


def _run(*args: str) -> subprocess.CompletedProcess[str]:
    return subprocess.run(
        [sys.executable, str(HERE / "memory_lint.py"), *args],
        capture_output=True, text=True,
    )


def setUpModule():
    """Read no per-user settings, as under the test runner (harmonic-forge#2158)."""
    patcher = unittest.mock.patch.dict(os.environ, {"XDG_CONFIG_HOME": "/nonexistent/test-run-xdg-config"})
    patcher.start()
    unittest.addModuleCleanup(patcher.stop)


class StoreResolution(unittest.TestCase):
    """TC1/TC2 — the defect this issue exists to fix."""

    def test_resolves_the_shared_store_from_settings(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            cfg = Path(tmp) / "config"
            cfg.mkdir()
            store = Path(tmp) / "store"
            store.mkdir()
            (cfg / "settings.json").write_text(
                json.dumps({"autoMemoryDirectory": str(store), "unrelated": "secret"}))
            os.environ["CLAUDE_CONFIG_DIR"] = str(cfg)
            try:
                self.assertEqual(lint.resolve_store(), store)
            finally:
                del os.environ["CLAUDE_CONFIG_DIR"]

    def test_the_resolved_store_agrees_from_every_repo(self) -> None:
        """TC1. `resolve_store` takes the repo root as an argument, so running
        it with three different roots is the same question the handoff asked by
        launching three sessions.

        **Hermetic as of harmonic-forge#500.** The first version read the
        operator's real `~/.claude/settings.json` and asserted three real repo
        paths collapsed to one — which is a property of that machine's
        configuration, not of this code. On CI, where no `autoMemoryDirectory`
        is set, the fallback correctly returns a different path per repo and
        the assertion failed on correct behaviour. The property worth pinning
        is the one the code owns: WHEN the key is set, every repo resolves to
        it."""
        with tempfile.TemporaryDirectory() as tmp:
            cfg = Path(tmp) / "config"
            cfg.mkdir()
            store = Path(tmp) / "shared-store"
            store.mkdir()
            (cfg / "settings.json").write_text(
                json.dumps({"autoMemoryDirectory": str(store)}))
            original = os.environ.get("CLAUDE_CONFIG_DIR")
            os.environ["CLAUDE_CONFIG_DIR"] = str(cfg)
            try:
                roots = [Path("/anywhere/HRSE2"), Path("/anywhere/harmonic-forge"),
                         Path("/somewhere/else/cymagraph-infra")]
                resolved = {lint.resolve_store(r) for r in roots}
            finally:
                if original is None:
                    os.environ.pop("CLAUDE_CONFIG_DIR", None)
                else:
                    os.environ["CLAUDE_CONFIG_DIR"] = original
        self.assertEqual(resolved, {store},
                         f"repos disagree on the store: {resolved}")

    def test_falls_back_to_the_repo_derived_path_without_the_key(self) -> None:
        """TC2 — no crash, and the fallback is the legacy shape."""
        with tempfile.TemporaryDirectory() as tmp:
            cfg = Path(tmp) / "config"
            cfg.mkdir()
            (cfg / "settings.json").write_text(json.dumps({"other": 1}))
            os.environ["CLAUDE_CONFIG_DIR"] = str(cfg)
            try:
                got = lint.resolve_store(Path("/home/x/Some_Repo"))
            finally:
                del os.environ["CLAUDE_CONFIG_DIR"]
        self.assertIn(".claude/projects", str(got))
        self.assertTrue(str(got).endswith("/memory"))

    def test_missing_settings_file_does_not_crash(self) -> None:
        os.environ["CLAUDE_CONFIG_DIR"] = "/nonexistent-dir-for-this-test"
        try:
            self.assertIsInstance(lint.resolve_store(), Path)
        finally:
            del os.environ["CLAUDE_CONFIG_DIR"]

    def test_first_output_line_names_the_store(self) -> None:
        out = _run("--store", str(CLEAN)).stdout
        self.assertTrue(out.splitlines()[0].startswith("store: "), out[:200])


class FixtureCounts(unittest.TestCase):
    """AC6's SHAPE (1 / 0 / 0), against the synthetic fixture. See the module
    docstring for why the frozen real store is not here."""

    def test_check1_reports_exactly_the_one_known_orphan(self) -> None:
        issues = lint.check_orphans(CONVENTIONS)
        self.assertEqual(len(issues), 1, issues)
        self.assertIn("feedback_the_orphan.md", issues[0])

    def test_check4_reports_zero_and_not_the_119_pre_fix_findings(self) -> None:
        broken, _refs = lint.check_broken_slugs(CONVENTIONS)
        self.assertEqual(broken, [], broken)

    def test_check5_reports_zero(self) -> None:
        self.assertEqual(lint.check_missing_frontmatter(CONVENTIONS), [])

    def test_the_exclusion_set_is_what_suppresses_the_extra_findings(self) -> None:
        """TC4 — add a `README.md`, then drop it from the exclusion set.

        Without this the counts above could be right by accident (the fixture
        simply not containing those files) rather than because the exclusion set
        does its job. harmonic-forge#493's own `README.md` is why this matters:
        it is both an orphan and frontmatter-less, so an unexcluded lint is red
        the day it lands.
        """
        with tempfile.TemporaryDirectory() as tmp:
            store = Path(tmp) / "store"
            shutil.copytree(CONVENTIONS, store)
            (store / "README.md").write_text("# Memory store\n\nNot a memory.\n")
            self.assertEqual(len(lint.check_orphans(store)), 1)
            self.assertEqual(len(lint.check_missing_frontmatter(store)), 0)
            original = lint.NON_MEMORY_FILES
            lint.NON_MEMORY_FILES = frozenset({"MEMORY.md"})
            try:
                self.assertEqual(len(lint.check_orphans(store)), 2)
                self.assertEqual(len(lint.check_missing_frontmatter(store)), 1)
            finally:
                lint.NON_MEMORY_FILES = original

    def test_both_naming_conventions_resolve(self) -> None:
        """The 119-false-positive cause, reproduced and then defeated.

        The fixture links by filename stem, by kebab `name:`, AND by a SHORTENED
        kebab `name:` — the third being the shape that makes a collision
        reachable and therefore the one worth pinning.
        """
        broken, _refs = lint.check_broken_slugs(CONVENTIONS)
        self.assertEqual(broken, [], broken)
        known, _ = lint.build_slug_index(CONVENTIONS)
        self.assertIn("marc_always_triggers_lanes", known)
        self.assertIn("feedback_marc_always_triggers_lanes", known)


class OverflowIndexes(unittest.TestCase):
    """harmonic-forge#983: `MEMORY.md` plus the `INDEX-*.md` files it links."""

    @staticmethod
    def _mem(store: Path, name: str) -> None:
        (store / name).write_text(
            f"---\nname: {name[:-3]}\ndescription: d\nmetadata:\n  type: feedback\n---\nbody\n")

    def _store(self, tmp: str) -> Path:
        store = Path(tmp)
        for n in ("INDEX-a.md", "INDEX-b.md", "INDEX-nested.md",
                  "feedback_in_a.md", "feedback_in_b.md", "feedback_in_nested.md"):
            self._mem(store, n)
        (store / "INDEX-a.md").write_text(
            (store / "INDEX-a.md").read_text()
            + "- [x](feedback_in_a.md)\n- [n](INDEX-nested.md)\n- [gone](feedback_gone.md)\n")
        (store / "INDEX-b.md").write_text((store / "INDEX-b.md").read_text() + "- [y](feedback_in_b.md)\n")
        (store / "INDEX-nested.md").write_text(
            (store / "INDEX-nested.md").read_text() + "- [z](feedback_in_nested.md)\n")
        (store / "MEMORY.md").write_text("- [A](INDEX-a.md)\n- [Missing](INDEX-missing.md)\n")
        return store

    def test_ac1_linked_from_a_linked_overflow_index_is_not_an_orphan(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            orphans = lint.check_orphans(self._store(tmp))
        self.assertFalse(any(o.startswith("feedback_in_a.md") for o in orphans), orphans)

    def test_ac2_an_unlinked_overflow_index_and_its_children_stay_orphans(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            orphans = lint.check_orphans(self._store(tmp))
        self.assertTrue(any(o.startswith("INDEX-b.md") for o in orphans), orphans)
        self.assertTrue(any(o.startswith("feedback_in_b.md") for o in orphans), orphans)

    def test_nested_overflow_index_is_not_followed(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            orphans = lint.check_orphans(self._store(tmp))
        self.assertFalse(any(o.startswith("INDEX-nested.md") for o in orphans), orphans)
        self.assertTrue(any(o.startswith("feedback_in_nested.md") for o in orphans), orphans)

    def test_ac3_dead_link_inside_a_linked_overflow_index_names_its_file(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            dead = lint.check_dead_links(self._store(tmp))
        self.assertIn("INDEX-a.md → (feedback_gone.md): file does not exist", dead)

    def test_dead_overflow_index_link_is_reported_once_and_skipped(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            dead = lint.check_dead_links(self._store(tmp))
        self.assertEqual([d for d in dead if "INDEX-missing.md" in d],
                         ["MEMORY.md → (INDEX-missing.md): file does not exist"])

    def test_non_utf8_overflow_index_does_not_crash_and_still_links(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            store = self._store(tmp)
            raw = (store / "INDEX-a.md").read_bytes() + b"- caf\x92 note\n"
            (store / "INDEX-a.md").write_bytes(raw)
            orphans = lint.check_orphans(store)
            lint.check_dead_links(store)
        self.assertFalse(any(o.startswith("feedback_in_a.md") for o in orphans), orphans)

    def test_index_cap_still_measures_memory_md_alone(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            store = self._store(tmp)
            self.assertEqual(lint.index_size(store)[0],
                             len((store / "MEMORY.md").read_text().splitlines()))


class RuleCheckBypass(unittest.TestCase):
    """harmonic-forge#981 AC6: Check 9 reports a feedback memory written around the gate."""

    @staticmethod
    def _mem(store: Path, name: str, *, mtype: str = "feedback", rule_check: str | None = None) -> None:
        extra = f"rule_check: {rule_check}\n" if rule_check else ""
        (store / name).write_text(
            f"---\nname: {name[:-3]}\ndescription: d\nmetadata:\n  type: {mtype}\n{extra}---\nbody\n")

    def test_unlisted_feedback_without_rule_check_is_reported(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            store = Path(tmp)
            self._mem(store, "feedback_new.md")
            self._mem(store, "lesson.md")  # typed feedback, other filename
            self._mem(store, "feedback_checked.md", rule_check="none (searched: x)")
            self._mem(store, "project_x.md", mtype="project")
            findings = promotion.check_rule_check(store)
        named = sorted(f.split(":")[0] for f in findings)
        self.assertEqual(named, ["feedback_new.md", "lesson.md"])

    def test_filename_alone_and_flat_type_are_each_reported(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            store = Path(tmp)
            self._mem(store, "feedback_untyped.md", mtype="project")
            (store / "flat.md").write_text("---\nname: flat\ntype: feedback\n---\nbody\n")
            named = sorted(f.split(":")[0] for f in promotion.check_rule_check(store))
        self.assertEqual(named, ["feedback_untyped.md", "flat.md"])

    def test_allowlisted_feedback_is_not_reported(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            store = Path(tmp)
            self._mem(store, "feedback_old.md")
            allow = store / "allow.txt"
            allow.write_text("# header\nfeedback_old.md\n")
            original = promotion.FEEDBACK_ALLOWLIST
            promotion.FEEDBACK_ALLOWLIST = allow
            try:
                self.assertEqual(promotion.check_rule_check(store), [])
            finally:
                promotion.FEEDBACK_ALLOWLIST = original


class NestedRuleCheck(unittest.TestCase):
    """harmonic-forge#1284: Check 9 reads a `rule_check` nested under
    `metadata:`, where the harness puts it; the hook's inputs never change."""

    VALID = "---\nname: a\ndescription: d\nmetadata:\n  type: feedback\n  rule_check: R-0039\n---\nbody\n"
    BAD = "---\nname: a\ndescription: d\nmetadata:\n  type: feedback\n  rule_check: none\n---\nbody\n"
    BOTH = ("---\nname: a\ndescription: d\nrule_check: none (searched: x)\nmetadata:\n"
            "  type: feedback\n  rule_check: nope\n---\nbody\n")

    def _check9(self, files: dict[str, str]) -> list[str]:
        with tempfile.TemporaryDirectory() as tmp:
            store = Path(tmp)
            for name, text in files.items():
                (store / name).write_text(text)
            original = promotion.FEEDBACK_ALLOWLIST
            promotion.FEEDBACK_ALLOWLIST = store / "no-allowlist.txt"
            try:
                return promotion.check_rule_check(store)
            finally:
                promotion.FEEDBACK_ALLOWLIST = original

    def test_check9_accepts_nested_rule_check(self) -> None:
        self.assertEqual(self._check9({"feedback_nested.md": self.VALID}), [])

    def test_check9_reports_malformed_nested_rule_check(self) -> None:
        for name, text in (("feedback_bad.md", self.BAD), ("feedback_both.md", self.BOTH)):
            with self.subTest(case=name):
                findings = self._check9({name: text})
                self.assertEqual(len(findings), 1, findings)
                self.assertIn("malformed gate frontmatter", findings[0])
                self.assertIn("`rule_check: ", findings[0])

    def test_nested_rule_check_never_reaches_hook_inputs(self) -> None:
        for text in (self.VALID, self.BAD):
            with self.subTest(text=text):
                gate = promotion.GateFrontmatter(text)
                self.assertIsNone(gate.rule_check)
                self.assertEqual(gate.errors, [])
        both = promotion.GateFrontmatter(self.BOTH)
        self.assertEqual(both.rule_check, "none (searched: x)")
        self.assertEqual(both.errors, [])

class IssueReferences(unittest.TestCase):
    """TC5 — `[[hrse#1303]]` is not a broken memory link."""

    def test_issue_refs_are_categorised_separately(self) -> None:
        broken, refs = lint.check_broken_slugs(CONVENTIONS)
        self.assertTrue(any("hrse#1303" in r for r in refs), refs)
        self.assertFalse(any("hrse#1303" in b for b in broken), broken)

    def test_issue_refs_do_not_affect_the_exit_code(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            store = Path(tmp) / "s"
            shutil.copytree(CLEAN, store)
            body = (store / "feedback_alpha.md").read_text()
            (store / "feedback_alpha.md").write_text(body + "\nSee [[hrse#1303]].\n")
            self.assertEqual(_run("--store", str(store), "--gate").returncode, 0)


class SlugCollisions(unittest.TestCase):
    """TC6 — a reachable collision must be loud, not silently weakening Check 4."""

    def test_two_files_normalizing_alike_is_a_gating_finding(self) -> None:
        broken, _ = lint.check_broken_slugs(DIRTY)
        hits = [b for b in broken if "normalize to the same key" in b]
        self.assertEqual(len(hits), 1, broken)
        self.assertIn("feedback-colliding-pair.md", hits[0])
        self.assertIn("feedback_colliding_pair.md", hits[0])

    def test_the_conventions_fixture_has_no_collisions(self) -> None:
        _known, collisions = lint.build_slug_index(CONVENTIONS)
        self.assertEqual(collisions, [])

    def test_slug_normalizes_both_conventions(self) -> None:
        self.assertEqual(lint._slug("Feedback-Foo-Bar"), "feedback_foo_bar")
        self.assertEqual(lint._slug("feedback_foo_bar"), "feedback_foo_bar")


class IndexCap(unittest.TestCase):
    """TC7."""

    def test_over_cap_fails_only_under_gate(self) -> None:
        self.assertEqual(_run("--store", str(DIRTY), "--gate").returncode, 1)
        self.assertEqual(_run("--store", str(DIRTY)).returncode, 0)

    def test_over_cap_is_reported_with_both_numbers(self) -> None:
        findings, _warn = lint.check_index_cap(DIRTY)
        self.assertTrue(any("exceeds the 200-line load cap" in f for f in findings), findings)

    def test_warns_at_eighty_percent_without_failing(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            store = Path(tmp) / "s"
            shutil.copytree(CLEAN, store)
            (store / "MEMORY.md").write_text("# Memory Index\n" + "x\n" * 180)
            findings, warnings = lint.check_index_cap(store)
            self.assertEqual(findings, [])
            self.assertTrue(any("lines" in w for w in warnings), warnings)


class ResumeNotes(unittest.TestCase):
    """harmonic-forge#2159: the note a `MEMORY.md` line calls LATEST is short and has one state."""

    HEAD = "---\nname: %s\ndescription: d\nmetadata:\n  type: project\n---\n\n## Current state\n"
    LATEST = "- [Note](%s) — LATEST for this lane\n"

    def setUp(self) -> None:
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.store = Path(tmp.name) / "s"
        shutil.copytree(CLEAN, self.store)

    def plant(self, name: str, *, length: int = 0, more: str = "", line: str = LATEST) -> str:
        """A note of exactly `length` characters when given, in multi-byte text, linked from the index."""
        text = self.HEAD % name.removesuffix(".md") + more
        (self.store / name).write_text(text + "é" * max(0, length - len(text)), encoding="utf-8")
        index = self.store / "MEMORY.md"
        index.write_text(index.read_text(encoding="utf-8") + line % name, encoding="utf-8")
        return name

    def test_a_long_note_and_a_stacked_note_each_warn(self) -> None:
        self.plant("project_resume_long.md", length=8001)
        self.plant("project_resume_two.md", more="\n## CURRENT STATE, older\n")
        warnings = lint.check_resume_notes(self.store)
        self.assertEqual(len(warnings), 2, warnings)
        self.assertIn("project_resume_long.md: 8001 characters", warnings[0])
        self.assertIn("project_resume_two.md: 2 current-state sections", warnings[1])

    def test_a_note_named_by_a_path_in_backticks_is_checked(self) -> None:
        """Lane 3's note is outside the store, so its index line holds a path and no link."""
        note = self.plant(str(self.store.parent / "lane3-resume.md"), length=8001, line="- Note: `%s` — LATEST\n")
        self.assertEqual(lint.check_resume_notes(self.store),
                         [f"{note}: 8001 characters, over the 8000 a resume note gets"])

    def test_a_note_at_the_limit_does_not_warn(self) -> None:
        self.plant("project_resume_good.md", length=8000)
        self.assertEqual(lint.check_resume_notes(self.store), [])

    def test_a_note_not_called_latest_is_not_checked(self) -> None:
        self.plant("project_resume_old.md", length=9000, line="- [Note](%s) — superseded\n")
        self.assertEqual(lint.check_resume_notes(self.store), [])

    def test_a_latest_line_whose_note_cannot_be_read_warns(self) -> None:
        """A note the check never read must not look like a good one."""
        index = self.store / "MEMORY.md"
        before = index.read_text(encoding="utf-8")
        not_utf8 = self.store.parent / "bad-resume.md"
        not_utf8.write_bytes(b"\xff\xfe")
        for name in (f"`{self.store.parent}/moved-resume.md`", "`~/no-such-folder/lane3-resume.md`",
                     f"`{not_utf8}`", "lane3-resume.md"):
            with self.subTest(name=name):
                index.write_text(f"{before}- Note: {name} — LATEST\n", encoding="utf-8")
                warnings = lint.check_resume_notes(self.store)
                self.assertEqual(len(warnings), 1, warnings)
                self.assertIn("no resume note could be read", warnings[0])

    def test_the_warning_never_changes_the_exit_code(self) -> None:
        self.plant("project_resume_long.md", length=9000)
        index = self.store / "MEMORY.md"
        index.write_text(index.read_text(encoding="utf-8") + "- Note: `/no/resume.md` — LATEST\n", encoding="utf-8")
        for args in ((), ("--gate",)):
            with self.subTest(args=args):
                done = _run("--store", str(self.store), *args)
                self.assertEqual(done.returncode, 0, done.stdout + done.stderr)
                self.assertIn("project_resume_long.md: 9000 characters", done.stdout)
                self.assertIn("/no/resume.md: called LATEST", done.stdout)


class IndexShare(unittest.TestCase):
    """harmonic-forge#1786: a section keeps to its budget, and a promoted lesson leaves `MEMORY.md`."""

    def setUp(self) -> None:
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.store = Path(tmp.name) / "s"
        shutil.copytree(CLEAN, self.store)

    def add(self, text: str) -> None:
        index = self.store / "MEMORY.md"
        index.write_text(index.read_text(encoding="utf-8") + text, encoding="utf-8")

    def section(self, name: str, size: int) -> str:
        """A section of exactly `size` bytes, most of them in two-byte characters."""
        head = f"## {name}\n"
        room = size - len(head.encode()) - 1
        return head + "x" * (room % 2) + "é" * (room // 2) + "\n"

    def test_the_budgets_fit_the_load_cap(self) -> None:
        self.assertLessEqual(sum(lint.SECTION_BUDGETS.values()) + lint.OTHER_SECTIONS_BUDGET, lint.MAX_INDEX_BYTES)

    def test_a_section_over_its_budget_fails_only_under_gate_and_is_named(self) -> None:
        name = "Other groups (read on demand)"
        self.add(self.section(name, lint.SECTION_BUDGETS[name] + 1) + "## Later\n")
        for args, code in (((), 0), (("--gate",), 1)):
            done = _run("--store", str(self.store), *args)
            self.assertEqual(done.returncode, code, done.stdout + done.stderr)
            self.assertIn(f"MEMORY.md § {name}: 2501 bytes, over its 2500-byte budget", done.stdout)

    def test_a_section_at_its_budget_is_fine(self) -> None:
        for name, budget in lint.SECTION_BUDGETS.items():
            self.add(self.section(name, budget))
        self.assertEqual(lint.check_section_budgets(self.store), [])

    def test_a_renamed_section_does_not_escape(self) -> None:
        self.add(self.section("Hard stops, renamed", 600) + self.section("Another", 401))
        found = lint.check_section_budgets(self.store)
        self.assertEqual(len(found), 1, found)
        self.assertIn("Hard stops, renamed, Another: 1001 bytes", found[0])

    def test_no_code_fence_hides_a_section(self) -> None:
        for fence in ("```\nx\n```\n", "```\nx\n  ```\n", "```x``` y\n", "```\n"):
            with self.subTest(fence=fence):
                self.assertEqual(lint.index_sections(f"## A\n{fence}## B\n"), {"A": 5 + len(fence), "B": 5})

    def test_a_dead_link_does_not_stop_the_promoted_check(self) -> None:
        self.add("- [Gone](feedback_gone.md)\n- [Alpha rule](feedback_alpha.md)\n")
        self.assertEqual([line.split(":")[0] for line in lint.check_promoted_lines(self.store)], ["feedback_alpha.md"])

    def test_a_promoted_line_fails_only_under_gate_and_an_overflow_line_is_fine(self) -> None:
        self.assertEqual(lint.check_promoted_lines(self.store), [])  # INDEX-promoted.md links it
        self.add("- [Alpha rule](feedback_alpha.md) — back in the index\n")
        for args, code in (((), 0), (("--gate",), 1)):
            done = _run("--store", str(self.store), *args)
            self.assertEqual(done.returncode, code, done.stdout + done.stderr)
            self.assertIn("feedback_alpha.md: promoted to R-0006", done.stdout)


class ExitContract(unittest.TestCase):
    """TC8, plus the half of the contract the handoff states but does not test."""

    def test_clean_fixture_is_green_under_gate(self) -> None:
        result = _run("--store", str(CLEAN), "--gate")
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        self.assertIn("no gating findings", result.stdout)

    def test_report_only_is_green_even_on_the_dirty_fixture(self) -> None:
        self.assertEqual(_run("--store", str(DIRTY)).returncode, 0)

    def test_a_missing_store_is_exit_2_not_a_silent_pass(self) -> None:
        self.assertEqual(_run("--store", "/nonexistent-store-xyz").returncode, 2)


class SessionStartDelivery(unittest.TestCase):
    """TC9 — the four cases. An empty stdout is a failure in every one."""

    def _invoke(self, store: Path | None = None) -> tuple[int, dict]:
        """Run the hook as a subprocess, optionally against a pinned store.

        **`store` exists because of harmonic-forge#500.** The healthy-store
        case previously inherited the ambient environment and so depended on
        the operator having a real memory store on disk. On CI there is none,
        the hook correctly reported the store as missing, and the test failed
        on correct behaviour. Pinning a fixture via `CLAUDE_CONFIG_DIR` — the
        same key `resolve_store` reads — makes "healthy" a property of the
        fixture rather than of whoever is running the suite.
        """
        env = dict(os.environ)
        tmpdir = None
        if store is not None:
            tmpdir = tempfile.TemporaryDirectory()
            cfg = Path(tmpdir.name)
            (cfg / "settings.json").write_text(
                json.dumps({"autoMemoryDirectory": str(store)}))
            env["CLAUDE_CONFIG_DIR"] = str(cfg)
        try:
            proc = subprocess.run(
                [sys.executable, str(HERE / "session_start_summary.py")],
                input="{}", capture_output=True, text=True, env=env)
        finally:
            if tmpdir is not None:
                tmpdir.cleanup()
        self.assertTrue(proc.stdout.strip(), "empty stdout is never a valid output")
        return proc.returncode, json.loads(proc.stdout)

    def test_healthy_store_emits_additional_context_and_exits_zero(self) -> None:
        rc, payload = self._invoke(store=CLEAN)
        self.assertEqual(rc, 0)
        self.assertEqual(payload["hookSpecificOutput"]["hookEventName"], "SessionStart")
        self.assertIn("memory:", payload["hookSpecificOutput"]["additionalContext"])
        self.assertNotIn("systemMessage", payload)

    def test_absent_store_still_emits_and_adds_system_message(self) -> None:
        original = lint.resolve_store
        lint.resolve_store = lambda *a, **k: Path("/nonexistent-store-abc")  # type: ignore[assignment]
        try:
            payload = summary.build_payload()
        finally:
            lint.resolve_store = original  # type: ignore[assignment]
        self.assertIn("systemMessage", payload)
        self.assertIn("was NOT checked", payload["hookSpecificOutput"]["additionalContext"])

    def test_unreadable_store_still_emits(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            store = Path(tmp) / "s"
            shutil.copytree(CLEAN, store)
            (store / "MEMORY.md").chmod(0o000)
            original = lint.resolve_store
            lint.resolve_store = lambda *a, **k: store  # type: ignore[assignment]
            try:
                payload = summary.build_payload()
            finally:
                lint.resolve_store = original  # type: ignore[assignment]
                (store / "MEMORY.md").chmod(0o644)
        self.assertIn("hookSpecificOutput", payload)
        self.assertIn("additionalContext", payload["hookSpecificOutput"])

    def test_a_raising_lint_still_emits_with_a_system_message(self) -> None:
        """harmonic-forge#500: `resolve_store` is pinned to a fixture here too.
        Without it, on a machine with no store the hook reported the MISSING
        STORE and never reached the injected failure — so the test asserted
        the wrong error text and failed for a reason unrelated to what it
        names."""
        def boom(*_a, **_k):
            raise RuntimeError("synthetic lint failure")

        original = lint.check_orphans
        original_resolve = lint.resolve_store
        lint.check_orphans = boom  # type: ignore[assignment]
        lint.resolve_store = lambda *a, **k: CLEAN  # type: ignore[assignment]
        try:
            payload = summary.build_payload()
        finally:
            lint.check_orphans = original  # type: ignore[assignment]
            lint.resolve_store = original_resolve  # type: ignore[assignment]
        self.assertIn("systemMessage", payload)
        self.assertIn("synthetic lint failure", payload["systemMessage"])
        self.assertIn("hookSpecificOutput", payload)


class ReadOnly(unittest.TestCase):
    """TC10 / AC5 — no run modifies the store."""

    def test_a_full_run_leaves_the_fixture_untouched(self) -> None:
        before = {p.name: p.stat().st_mtime_ns for p in CONVENTIONS.glob("*.md")}
        _run("--store", str(CONVENTIONS), "--gate")
        after = {p.name: p.stat().st_mtime_ns for p in CONVENTIONS.glob("*.md")}
        self.assertEqual(before, after)

    def test_the_lint_source_holds_no_write_call(self) -> None:
        src = (HERE / "memory_lint.py").read_text()
        for forbidden in ("write_text(", "unlink(", "open(", "mkdir(", "rmtree("):
            self.assertNotIn(forbidden, src, f"{forbidden} in a read-only lint")


class Wiring(unittest.TestCase):
    """TC11 / TC12 / AC4 — the runners actually call it."""

    def test_forge_check_task_invokes_the_lint(self) -> None:
        # harmonic-forge#802: the lint lives in ci-check, the CI-runnable
        # subset check now depends on -- not in check's own body, which
        # holds only the machine-local steps CI cannot run.
        body = (FORGE_ROOT / "mise.toml").read_text()
        ci_check = body[body.index("[tasks.ci-check]"):body.index("[tasks.check]")]
        self.assertIn("tools/memory/memory_lint.py", ci_check)
        self.assertIn("--gate", ci_check)

    def test_forge_gate_runs_against_a_fixture_not_the_live_store(self) -> None:
        """The live store cannot be gated — no commit could turn it green."""
        body = (FORGE_ROOT / "mise.toml").read_text()
        ci_check = body[body.index("[tasks.ci-check]"):body.index("[tasks.check]")]
        self.assertIn("testdata/clean", ci_check)

    def test_the_memory_suite_is_actually_discovered(self) -> None:
        """harmonic-forge#447: a suite `mise run check` never loads ships dead."""
        run_tests = (FORGE_ROOT / "tools" / "run_tests.py").read_text()
        self.assertIn('"memory"', run_tests)


class AgingCheckTests(unittest.TestCase):
    """harmonic-forge#500 — Check 8, and the inverted grandfathering.

    The inversion is the whole point: harmonic-forge#494 would have gated
    only files that HAD `first_seen:`, and zero of the live store's 144
    `feedback_*` files had it, so the check would have gated on nothing on
    delivery. Here a missing field is itself the finding.
    """

    #: harmonic-forge#686 preclose side-finding, same class as F500's own
    #: `PreCloseRegressionTests.test_fixtures_are_immune_to_the_calendar`
    #: below: `testdata/aging/*.md` all carry an absolute `first_seen:
    #: 2026-09-04` with no `promoted:` grandfathering, and this class never
    #: pinned `today` the way the CLEAN fixture's own gate call does. It
    #: crossed the same 14-day threshold on 2026-09-18 -- a second copy of
    #: the exact time bomb F500 already found and fixed once, in a sibling
    #: fixture set that didn't get the same fix. Pinned to 2 days after
    #: `first_seen`, matching `feedback_fresh.md`'s own "two days old" text.
    _TODAY = datetime.date(2026, 9, 6)

    def _findings(self, store: Path) -> list[str]:
        return promotion.check_aging(store, today=self._TODAY)

    def _named(self, store: Path, filename: str) -> list[str]:
        return [f for f in self._findings(store) if f.startswith(filename)]

    def test_ac3_a_file_missing_first_seen_is_itself_a_finding(self) -> None:
        """The inversion. Under #494's original grandfathering this file
        would have been SKIPPED, which is exactly how the check gated on
        nothing."""
        found = self._named(AGING, "feedback_no_first_seen.md")
        self.assertEqual(len(found), 1, found)
        self.assertIn("missing first_seen", found[0])

    def test_ac3_the_missing_field_finding_gates(self) -> None:
        """Not merely reported: it must reach exit 1 under `--gate`."""
        self.assertEqual(lint.run(AGING, gate=True, today=self._TODAY), 1)

    def test_ac4_instances_over_threshold_without_promoted_fails(self) -> None:
        found = self._named(AGING, "feedback_recurred_unpromoted.md")
        self.assertEqual(len(found), 1, found)
        self.assertIn("instances=3", found[0])
        self.assertIn("allow_unpromoted.toml", found[0])

    def test_ac4_a_valid_promoted_marker_clears_it(self) -> None:
        """Same instances count, but promoted to an ID that exists in a
        registry and shrunk to a pointer -- no finding at all."""
        self.assertEqual(self._named(AGING, "feedback_promoted_ok.md"), [])

    def test_ac4_a_promoted_file_over_the_pointer_size_fails(self) -> None:
        """A 2 KB "pointer" is the original incident log with a marker bolted
        on, and still costs its full weight in every session."""
        found = self._named(AGING, "feedback_promoted_too_big.md")
        self.assertEqual(len(found), 1, found)
        self.assertIn("> 600", found[0])

    def test_a_promoted_id_absent_from_both_registries_fails(self) -> None:
        found = self._named(AGING, "feedback_promoted_unknown_id.md")
        self.assertEqual(len(found), 1, found)
        self.assertIn("neither rule registry", found[0])

    def test_a_fresh_one_off_never_fires(self) -> None:
        """The check must not simply flag everything -- a memory under both
        thresholds is the normal case and has to stay silent, or the signal
        is worthless."""
        self.assertEqual(self._named(AGING, "feedback_fresh.md"), [])

    def test_the_clean_fixture_stays_green_under_the_new_check(self) -> None:
        """`mise run check` gates against `testdata/clean`. Adding Check 8
        without updating that fixture would have turned the repo's own gate
        red on landing -- the same self-inflicted failure harmonic-forge#494
        hit with its README."""
        self.assertEqual(promotion.check_aging(CLEAN, today=self._TODAY), [])
        self.assertEqual(lint.run(CLEAN, gate=True, today=self._TODAY), 0)

    def test_only_feedback_files_are_aged(self) -> None:
        """`project_*`/`reference_*`/`user_*` memories are not lessons and
        carry no promotion obligation; the policy is about feedback."""
        names = [f.split(":")[0] for f in self._findings(AGING)]
        self.assertTrue(all(n.startswith("feedback") for n in names), names)

    def test_allow_unpromoted_requires_a_reason(self) -> None:
        """An entry with an empty reason must not silence the finding: an
        exemption with no stated reason is indistinguishable from an
        oversight."""
        with tempfile.TemporaryDirectory() as tmp:
            store = Path(tmp)
            shutil.copytree(AGING, store, dirs_exist_ok=True)
            allow = Path(tmp) / "allow.toml"
            allow.write_text('feedback_recurred_unpromoted.md = ""\n')
            with unittest.mock.patch.object(promotion, "_ALLOW_UNPROMOTED", allow):
                found = [f for f in promotion.check_aging(store)
                         if f.startswith("feedback_recurred_unpromoted.md")]
        self.assertEqual(len(found), 1, "empty reason must not exempt")

    def test_allow_unpromoted_with_a_real_reason_exempts(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            store = Path(tmp)
            shutil.copytree(AGING, store, dirs_exist_ok=True)
            allow = Path(tmp) / "allow.toml"
            allow.write_text(
                'feedback_recurred_unpromoted.md = "judgment call, no predicate"\n')
            with unittest.mock.patch.object(promotion, "_ALLOW_UNPROMOTED", allow):
                found = [f for f in promotion.check_aging(store)
                         if f.startswith("feedback_recurred_unpromoted.md")]
        self.assertEqual(found, [])


class PreCloseRegressionTests(unittest.TestCase):
    """The five defects `preclose-inspection` found in F500's first draft.

    Each is pinned here because each was invisible in the diff that
    introduced it: three were time- or environment-dependent, and two were
    silent mis-scorings that only showed against the live store.
    """

    def test_fixtures_are_immune_to_the_calendar(self) -> None:
        """FINDING 1: `clean/feedback_alpha.md` pins an absolute
        `first_seen:`, so on 2026-09-15 it crossed the 14-day threshold and
        turned harmonic-forge's own commit gate and CI red with no code
        change. The gate now pins `--today`; this asserts the flag actually
        governs, so the fixture cannot age out again."""
        self.assertEqual(
            promotion.check_aging(CLEAN, today=datetime.date(2026, 12, 25)), [],
            "the clean fixture must stay green at ANY date")
        self.assertEqual(lint.run(CLEAN, gate=True,
                                  today=datetime.date(2030, 1, 1)), 0)

    def test_the_gate_pins_today_for_every_fixture_run(self) -> None:
        """The wiring half of the same finding: an unpinned fixture run in
        `mise run check` is a time bomb whose expiry is invisible in the diff
        that plants it."""
        check = (FORGE_ROOT / "mise.toml").read_text()
        check = check[check.index("[tasks.check]"):check.index("[tasks.memory-backfill]")]
        for line in check.splitlines():
            if "memory_lint.py" in line and "--store" in line:
                self.assertIn("--today", line, f"unpinned fixture run: {line}")

    def test_the_aging_assertion_pins_exit_code_one(self) -> None:
        """FINDING 5: `run()` returns 2 for a MISSING store, so a bare
        non-zero test passed if the fixture were deleted — while the comment
        above it claimed the check was proven."""
        check = (FORGE_ROOT / "mise.toml").read_text()
        self.assertIn('test "$rc" -eq 1', check)
        self.assertEqual(lint.run(TESTDATA / "does_not_exist", gate=True), 2,
                         "a missing store must be distinguishable from a finding")

    def test_promoted_ids_validate_without_a_home_directory(self) -> None:
        """FINDING 2: `_corpus()` read registries only from absolute
        `Path.home()` paths, which exist on no CI runner. `rule_ids` came
        back empty there and `promoted:` validation silently became a no-op,
        so any string acted as a promotion marker."""
        _mise, rule_ids, _roots = lint._corpus()
        self.assertTrue(rule_ids, "no rule IDs resolved — validation is a no-op")
        self.assertIn(str(FORGE_ROOT / "tools" / "rules" / "registry.toml"),
                      [str(FORGE_ROOT / "tools" / "rules" / "registry.toml")])
        self.assertTrue(
            (FORGE_ROOT / "tools" / "rules" / "registry.toml").is_file(),
            "the in-repo registry is what makes this work off the operator's box")


class InstanceParsingTests(unittest.TestCase):
    """FINDING 3: `instances:` was scored from advice prose and from
    citations of OTHER memories' enumerations. A wrong count does not merely
    misreport — for a file under the age threshold it is the sole reason a
    gating promotion obligation appears, so it invents work.
    """

    def setUp(self) -> None:
        sys.path.insert(0, str(HERE))
        import backfill_frontmatter
        self.parse = backfill_frontmatter.parse_instances

    def test_advice_prose_is_not_a_count(self) -> None:
        self.assertEqual(
            self.parse("retry the connection check at least once or twice "
                       "after a brief pause.")[0], 1)

    def test_narrating_one_incident_twice_is_not_two_incidents(self) -> None:
        self.assertEqual(
            self.parse('`check_lane3_ready.py` reported "ready" — twice, '
                       "before and after the edit.")[0], 1)

    def test_advice_to_not_wait_for_a_second_time_is_not_a_count(self) -> None:
        self.assertEqual(
            self.parse("Do this immediately — don't wait to be asked a "
                       "second time.")[0], 1)

    def test_a_citation_of_another_memorys_enumeration_is_not_borrowed(self) -> None:
        self.assertEqual(
            self.parse("Same shape as [[feedback_git_er_done_bias]] instance 4.")[0], 1)

    def test_a_line_leading_enumeration_heading_is_a_count(self) -> None:
        self.assertEqual(self.parse("**Instance 6 (2026-08-27):** it happened.")[0], 6)
        self.assertEqual(self.parse("**Tenth instance** — again.")[0], 10)

    def test_a_cardinal_count_mid_sentence_is_still_a_count(self) -> None:
        """Deliberately NOT line-anchored: "confirmed six times" is genuine
        prose, unlike the enumeration headings above."""
        self.assertEqual(self.parse("This was corrected four times.")[0], 4)
        self.assertEqual(self.parse("confirmed six times across sessions")[0], 6)

    def test_a_recurrence_verb_near_twice_is_a_count(self) -> None:
        self.assertEqual(self.parse("Recurred twice in one session.")[0], 2)

    def test_the_highest_stated_count_wins(self) -> None:
        """A file recording both an early and a later occurrence has recurred
        the later number of times."""
        self.assertEqual(
            self.parse("**8th occurrence** here.\n\n**Tenth instance** later.")[0], 10)


class FrontmatterParserTests(unittest.TestCase):
    """harmonic-forge#500: the parser had to learn to leave the nested
    `metadata:` block, or every field the backfill appends reads as missing.
    """

    def test_a_top_level_key_after_the_metadata_block_is_seen(self) -> None:
        text = ("---\nname: x\ndescription: y\nmetadata:\n  type: feedback\n"
                "  modified: 2026-01-01\nfirst_seen: 2026-02-03\ninstances: 4\n---\n\nbody\n")
        fm = lint._parse_frontmatter(text)
        self.assertEqual(fm.get("first_seen"), "2026-02-03")
        self.assertEqual(fm.get("instances"), "4")
        self.assertEqual(fm.get("metadata.type"), "feedback")

    def test_a_nested_key_is_still_not_read_as_top_level(self) -> None:
        """The dedent rule must not go the other way: an indented key stays
        nested, or `metadata.type` would collide with a top-level `type`."""
        text = ("---\nname: x\nmetadata:\n  type: feedback\n"
                "  instances: 99\n---\n\nbody\n")
        fm = lint._parse_frontmatter(text)
        self.assertNotIn("instances", fm)

    def test_nested_markers_are_read_as_metadata_keys(self) -> None:
        """harmonic-forge#1282 AC1: the harness nests these four under
        `metadata:`; each is read as `metadata.<key>` and through `field`."""
        text = ("---\nname: x\nmetadata:\n  type: feedback\n  first_seen: 2026-10-01\n"
                "  instances: 37\n  promoted: \"R-0419\"\n"
                "  rule_check: 'none (searched: x)'\n---\n\nbody\n")
        fm = lint._parse_frontmatter(text)
        expected = {"first_seen": "2026-10-01", "instances": "37",
                    "promoted": "R-0419", "rule_check": "none (searched: x)"}
        for key, value in expected.items():
            with self.subTest(key=key):
                self.assertNotIn(key, fm)
                self.assertEqual(fm[f"metadata.{key}"], value)
                self.assertEqual(lint.field(fm, key), value)

    def test_top_level_marker_wins_over_nested(self) -> None:
        text = ("---\nname: x\ninstances: 4\nmetadata:\n  type: feedback\n"
                "  instances: 99\n---\n\nbody\n")
        fm = lint._parse_frontmatter(text)
        self.assertEqual(lint.field(fm, "instances"), "4")
        self.assertEqual(lint.field(fm, "promoted"), "")


class NestedAgingTests(unittest.TestCase):
    """harmonic-forge#1282 AC3: `check_aging` reads nested markers."""

    def test_aging_reads_nested_fields(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            store = Path(tmp)
            (store / "feedback_nested.md").write_text(
                "---\nname: feedback_nested\ndescription: d\nmetadata:\n"
                "  type: feedback\n  first_seen: 2026-09-04\n  instances: 1\n---\n\nbody\n",
                encoding="utf-8")
            findings = promotion.check_aging(store, today=datetime.date(2026, 9, 6))
        self.assertEqual([f for f in findings if "missing" in f], [])
        self.assertEqual([f for f in findings if "feedback_nested" in f], [])

    def test_aging_reads_nested_promoted(self) -> None:
        """harmonic-forge#1282 preclose pass 1 survivor: over both promotion
        thresholds, a nested `promoted` naming a real rule clears the
        'needs promoted' finding."""
        with tempfile.TemporaryDirectory() as tmp:
            store = Path(tmp)
            (store / "feedback_p.md").write_text(
                "---\nname: feedback_p\ndescription: d\nmetadata:\n"
                "  type: feedback\n  first_seen: 2026-09-04\n  instances: 37\n"
                "  promoted: R-0039\n---\n\nPromoted to R-0039.\n", encoding="utf-8")
            findings = promotion.check_aging(store, today=datetime.date(2026, 11, 7))
        self.assertEqual([f for f in findings if "feedback_p" in f], [])


class NestedBackfillTests(unittest.TestCase):
    """harmonic-forge#1282 AC6: a nested marker counts as present."""

    def test_backfill_skips_nested_fields(self) -> None:
        sys.path.insert(0, str(HERE))
        import backfill_frontmatter
        with tempfile.TemporaryDirectory() as tmp:
            store = Path(tmp)
            (store / "feedback_nested.md").write_text(
                "---\nname: feedback_nested\ndescription: d\nmetadata:\n"
                "  type: feedback\n  first_seen: 2026-09-04\n  instances: 3\n---\n\nbody\n",
                encoding="utf-8")
            rows = backfill_frontmatter.plan(store)
        row = next(r for r in rows if r["file"] == "feedback_nested.md")
        self.assertIsNone(row["first_seen"])
        self.assertIsNone(row["instances"])

    def test_backfill_skips_blank_nested_fields(self) -> None:
        """harmonic-forge#1282 preclose pass 1 survivor (cross-family): a nested
        key with no value still counts as present, so backfill plans no
        top-level value beside it."""
        sys.path.insert(0, str(HERE))
        import backfill_frontmatter
        with tempfile.TemporaryDirectory() as tmp:
            store = Path(tmp)
            (store / "feedback_blank.md").write_text(
                "---\nname: feedback_blank\ndescription: d\nmetadata:\n"
                "  type: feedback\n  first_seen:\n  instances:\n---\n\nbody\n",
                encoding="utf-8")
            rows = backfill_frontmatter.plan(store)
        row = next(r for r in rows if r["file"] == "feedback_blank.md")
        self.assertIsNone(row["first_seen"])
        self.assertIsNone(row["instances"])


class LearningOff(unittest.TestCase):
    """harmonic-forge#2158 AC5: the storage checks report the same with learning on
    or off, and only checks 8 and 9 follow the switch."""

    def _report(self, store: Path, value: str) -> tuple[int, list[str]]:
        with tempfile.TemporaryDirectory() as xdg:
            config = Path(xdg) / "harmonic-forge"
            config.mkdir()
            (config / "instance.toml").write_text(f'lane_hook_overlay = "{value}"\n', encoding="utf-8")
            result = subprocess.run(
                [sys.executable, str(HERE / "memory_lint.py"), "--store", str(store), "--gate",
                 "--today", "2026-09-06"],
                env={**os.environ, "XDG_CONFIG_HOME": xdg}, capture_output=True, text=True)
        self.assertEqual(result.stderr, "")
        return result.returncode, result.stdout.splitlines()

    @staticmethod
    def _checks(lines: list[str]) -> dict[str, list[str]]:
        """Each check's status line and the findings under it, by its label."""
        found: dict[str, list[str]] = {}
        label = ""
        for line in lines:
            if line.startswith("         "):
                found[label].append(line)
            elif line.startswith("  ") and "Check " in line:
                label = line[line.index("Check "):]
                found[label] = [line]
        return found

    def test_only_checks_8_and_9_follow_the_switch(self) -> None:
        for store in (CLEAN, AGING):
            on = self._checks(self._report(store, "operator")[1])
            self.assertEqual(sorted(k.split(" — ")[0] for k in on),
                             ["Check 1", "Check 10", "Check 11", "Check 12", "Check 2", "Check 3", "Check 4", "Check 4", "Check 5",
                              "Check 6", "Check 6", "Check 7", "Check 8", "Check 9"])
            for value in ("learning", "belt", "none"):
                with self.subTest(store=store.name, value=value):
                    code, lines = self._report(store, value)
                    learning = value == "learning"
                    self.assertEqual(self._checks(lines), on if learning else
                                     {k: v for k, v in on.items() if k.split(" — ")[0] not in ("Check 8", "Check 9")})
                    self.assertEqual(any("Checks 8 and 9 (promotion) are off" in x for x in lines), not learning)
                    self.assertEqual(code, 1 if learning and store == AGING else 0)


if __name__ == "__main__":
    unittest.main()
