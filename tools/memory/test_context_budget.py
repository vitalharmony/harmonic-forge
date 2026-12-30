#!/usr/bin/env python3
"""Tests for `context_budget.py` (harmonic-forge#497).

Every test builds its own repo tree under a temp `HOME`. That is not
fastidiousness: harmonic-forge#500's own tests had to be made hermetic in a
follow-up PR (#505) after they read the operator's real machine state and
turned CI red on `main`. The same mistake is cheaper to not make twice.

The property under test is the *membership* of the measured surface, not the
byte total. A total is trivially correct once the set is right, and asserting
one would pin the tests to the operator's current directive sizes.
"""
from __future__ import annotations

import json
import os
import re
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parent))

import context_budget as cb


class SurfaceTestBase(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.root = Path(self._tmp.name)
        self.home = self.root / "home"
        self.repo = self.root / "repo"
        (self.home / ".claude").mkdir(parents=True)
        self.repo.mkdir()
        self._env = mock.patch.dict(
            os.environ, {"CLAUDE_CONFIG_DIR": str(self.home / ".claude")})
        self._env.start()
        self.addCleanup(self._env.stop)
        self.addCleanup(self._tmp.cleanup)

    def write(self, rel: str, text: str) -> Path:
        path = self.repo / rel
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(text, encoding="utf-8")
        return path

    def user_md(self, text: str) -> Path:
        path = self.home / ".claude" / "CLAUDE.md"
        path.write_text(text, encoding="utf-8")
        return path

    def categories(self) -> dict[str, list[str]]:
        out: dict[str, list[str]] = {}
        for category, path, _size in cb.surface(self.repo):
            out.setdefault(category, []).append(Path(path).name)
        return out


class MembershipTests(SurfaceTestBase):
    def test_the_standing_surface_is_counted(self) -> None:
        self.user_md("user directives\n")
        self.write("CLAUDE.md", "project directives\n")
        self.write(".claude/rules/unscoped.md", "always injected\n")
        cats = self.categories()
        self.assertEqual(cats["user CLAUDE.md"], ["CLAUDE.md"])
        self.assertEqual(cats["project CLAUDE.md"], ["CLAUDE.md"])
        self.assertEqual(cats["unscoped rule"], ["unscoped.md"])

    def test_an_unimported_root_dotfile_is_not_counted(self) -> None:
        """A root dotfile the harness does not inject adds nothing to the
        surface, however large: only named and imported files count. Being
        present in the repo is not the same as being loaded."""
        self.write("CLAUDE.md", "project\n")
        self.write(".editorconfig", "x" * 5000)
        self.assertNotIn("rules file", self.categories())
        self.assertEqual(sum(s for _c, _p, s in cb.surface(self.repo)), 8)

    def test_globs_frontmatter_is_still_always_loaded(self) -> None:
        """`globs:` reads like a scope key and is not one. A rules file
        carrying it is injected at session start regardless of what file is
        open, so excluding it under-reports — the failure mode this module
        exists to avoid."""
        self.write(".claude/rules/globbed.md",
                   "---\nglobs: 'backend/**/*.py'\n---\nbody\n")
        self.assertIn("globbed.md", self.categories()["unscoped rule"])

    def test_path_scoped_rules_are_excluded(self) -> None:
        """They are injected on a file match, not at session start. Counting
        them would inflate the figure with text most sessions never load, and
        the budget would then be tuned against a number nothing pays."""
        self.write(".claude/rules/always.md", "no frontmatter, always loaded\n")
        for key in ("appliesTo", "paths", "scope"):
            with self.subTest(key=key):
                self.write(f".claude/rules/{key}.md",
                           f"---\n{key}: 'backend/**/*.py'\n---\nbody\n")
        names = self.categories()["unscoped rule"]
        self.assertEqual(names, ["always.md"])

    def test_a_scope_word_in_prose_does_not_exclude_a_rule(self) -> None:
        """`_is_path_scoped` reads the frontmatter only. A rule file that
        *discusses* scoping is still always-loaded, and dropping it would
        under-report the very number this tool exists to report."""
        self.write(".claude/rules/prose.md",
                   "# Rules\n\nSome rules use `globs:` to declare a scope. "
                   "This one does not.\n")
        self.assertIn("prose.md", self.categories()["unscoped rule"])

    def test_a_scope_key_below_the_frontmatter_block_is_prose(self) -> None:
        body = "---\nname: r\n---\n" + ("filler line\n" * 200) + "paths: '**/*'\n"
        self.write(".claude/rules/late.md", body)
        self.assertIn("late.md", self.categories()["unscoped rule"])

    def test_a_long_frontmatter_block_still_reaches_its_scope_key(self) -> None:
        """The scan window was 600 bytes and failed silently in the wrong
        direction: a path-scoped file whose frontmatter ran past the cap never
        reached its own `paths:` and was counted as always-loaded."""
        long_desc = "d" * 2000
        self.write(".claude/rules/verbose.md",
                   f"---\ndescription: \"{long_desc}\"\npaths:\n  - 'backend/**'\n---\nbody\n")
        self.assertNotIn("unscoped rule", self.categories())

    def test_an_unclosed_frontmatter_block_counts_as_unscoped(self) -> None:
        """No closing delimiter within the window means the classification is
        unknown. Over-reporting shows up in the table; under-reporting does
        not, so unknown resolves to counted."""
        self.write(".claude/rules/broken.md", "---\npaths: 'x'\nbody with no close\n")
        self.assertIn("broken.md", self.categories()["unscoped rule"])

    def test_the_memory_index_is_counted(self) -> None:
        """~20% of the measured total for HRSE2, and an explicit item in the
        issue's scope. Every other category was pinned; this one was not, so
        deleting the row left the suite green."""
        store = self.home / "memory-store"
        store.mkdir(parents=True)
        (store / "MEMORY.md").write_text("x" * 777, encoding="utf-8")
        with mock.patch.object(cb, "resolve_store", return_value=store):
            cats: dict[str, list[str]] = {}
            for category, path, _size in cb.surface(self.repo):
                cats.setdefault(category, []).append(Path(path).name)
            self.assertEqual(cats["memory index"], ["MEMORY.md"])
            self.assertEqual(sum(s for _c, _p, s in cb.surface(self.repo)), 777)

    def test_at_imports_are_resolved_relative_to_the_importer(self) -> None:
        self.write("docs/imported.md", "imported body\n")
        self.write("CLAUDE.md", "top\n@docs/imported.md\n")
        self.assertEqual(self.categories()["project @import"], ["imported.md"])

    def test_a_dangling_import_is_skipped_not_raised(self) -> None:
        self.write("CLAUDE.md", "top\n@docs/nope.md\n")
        self.assertNotIn("project @import", self.categories())

    def test_an_at_sign_mid_line_is_not_an_import(self) -> None:
        """`@` inside prose (an email, a mention) is not import syntax."""
        self.write("docs/imported.md", "x\n")
        self.write("CLAUDE.md", "mail marc@vital-harmony.com and @docs/imported.md\n")
        self.assertNotIn("project @import", self.categories())

    def test_absent_files_contribute_nothing(self) -> None:
        """An empty repo must report an empty surface, not raise."""
        self.assertEqual(cb.surface(self.repo), [])


class PlatformOwnRulesTests(SurfaceTestBase):
    """harmonic-forge#909 preclose: in a platform worktree `.claude/rules/`
    links point at the main checkout, so following them measured another
    branch's copy and the gate never saw this one."""

    def setUp(self) -> None:
        super().setUp()
        self.write("sync_rules.py", 'UNIVERSAL_RULE_FILES = ["shared.md"]\n')
        self.own = self.write("rules/shared.md", "x" * 100)
        self.elsewhere = self.root / "main-checkout" / "rules" / "shared.md"
        self.elsewhere.parent.mkdir(parents=True)
        self.elsewhere.write_text("y" * 900, encoding="utf-8")

    def sizes(self) -> dict[str, int]:
        return {str(Path(p).relative_to(self.repo)): n
                for _c, p, n in cb.surface(self.repo) if str(p).startswith(str(self.repo))}

    def test_a_link_to_another_checkout_measures_this_ones_file(self) -> None:
        (self.repo / ".claude" / "rules").mkdir(parents=True)
        (self.repo / ".claude" / "rules" / "shared.md").symlink_to(self.elsewhere)
        self.assertEqual(self.sizes(), {".claude/rules/shared.md": 100})

    def test_an_absent_link_still_measures_the_declared_rule(self) -> None:
        self.assertEqual(self.sizes(), {".claude/rules/shared.md": 100})

    def test_an_annotated_declaration_is_read(self) -> None:
        self.write("sync_rules.py", 'UNIVERSAL_RULE_FILES: list[str] = ["shared.md"]\n')
        self.assertEqual(self.sizes(), {".claude/rules/shared.md": 100})

    def test_an_unreadable_declaration_is_an_error_not_a_fallback(self) -> None:
        for text in ('UNIVERSAL_RULE_FILES = sorted(["shared.md"])\n',
                     "OTHER = []\n", "def broken(:\n",
                     'UNIVERSAL_RULE_FILES = "shared.md"\n',
                     'UNIVERSAL_RULE_FILES = ["shared.md", "gone.md"]\n'):
            with self.subTest(text=text):
                self.write("sync_rules.py", text)
                with self.assertRaises(cb.PlatformRulesError):
                    cb.surface(self.repo)

    def test_a_consuming_repo_still_follows_its_link(self) -> None:
        (self.repo / "sync_rules.py").unlink()
        (self.repo / ".claude" / "rules").mkdir(parents=True)
        (self.repo / ".claude" / "rules" / "shared.md").symlink_to(self.elsewhere)
        self.assertEqual(self.sizes(), {".claude/rules/shared.md": 900})


class ReportingTests(SurfaceTestBase):
    def setUp(self) -> None:
        super().setUp()
        self.write("CLAUDE.md", "x" * 1000)

    def test_the_summary_states_the_total_and_no_verdict(self) -> None:
        self.write("CLAUDE.md", "x" * 70_000)
        line = cb.summary_line(self.repo)
        self.assertIn("70KB in total", line)
        self.assertIn("ceiling 48KB", line)
        self.assertNotRegex(line, r"\bOVER\b|\bok\b")

    def test_the_removed_flags_exit_two_and_a_large_surface_exits_zero(self) -> None:
        import contextlib
        import io

        self.write("CLAUDE.md", "x" * 70_000)
        for flags in (["--gate"], ["--budget", "100"]):
            with self.subTest(flags=flags), contextlib.redirect_stderr(io.StringIO()), \
                    self.assertRaises(SystemExit) as stop:
                cb.main(["--repo", str(self.repo), *flags])
            self.assertEqual(stop.exception.code, 2)
        for flags in ([], ["--summary"], ["--json"]):
            with self.subTest(flags=flags), contextlib.redirect_stdout(io.StringIO()):
                self.assertEqual(cb.main(["--repo", str(self.repo), *flags]), 0)

    def test_json_is_parseable_and_totals_agree(self) -> None:
        import io

        out = io.StringIO()
        with mock.patch.object(sys, "stdout", out):
            cb.main(["--repo", str(self.repo), "--json"])
        payload = json.loads(out.getvalue())
        self.assertEqual(payload["total_bytes"],
                         sum(f["bytes"] for f in payload["files"]))
        self.assertEqual(payload["total_bytes"], 1000)

    def test_the_table_states_the_ceiling_and_no_verdict(self) -> None:
        self.write("CLAUDE.md", "x" * 70_000)
        text, total = cb.report(self.repo)
        self.assertIn("ceiling 48000 for the repo's own files", text)
        self.assertNotIn("OVER", text)
        self.assertEqual(total, 70_000)

    def test_neither_output_changes_its_words_with_size(self) -> None:
        """A verdict in any wording would appear at one size and not the other."""
        for render in (lambda: cb.report(self.repo)[0], lambda: cb.summary_line(self.repo)):
            texts = []
            for size in (10_000, 70_000):
                self.write("CLAUDE.md", "x" * size)
                texts.append(re.sub(r" *\d+", " N", render()))
            self.assertEqual(texts[0], texts[1])


if __name__ == "__main__":
    unittest.main()
