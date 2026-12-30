#!/usr/bin/env python3
"""The IDE guide claims only what was tested, and a release retests it (harmonic-forge#2185)."""
from __future__ import annotations

import json
import re
import sys
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
from test_quickstart_text import LINK, ROOT, anchors, quickstart  # noqa: E402

PAGE = ROOT / "docs" / "ide.md"
STEP = ".claude/release/ide-retest.md"
TESTED = re.compile(r"Tested on \d{4}-\d\d-\d\d")


def text(path: Path = PAGE) -> str:
    return path.read_text(encoding="utf-8")


def flat(value: str) -> str:
    return " ".join(value.split())


def section(title: str) -> str:
    found = re.search(rf"^## {re.escape(title)}\n(.*?)(?=^## |\Z)", text(), re.M | re.S)
    if found is None:
        raise AssertionError(f"the guide has no section {title!r}")
    return found.group(1)


def rows() -> dict[str, tuple[str, str]]:
    """`{surface: (label, tested with)}` from the support table."""
    found = re.findall(r"^\| (.+?) \| (.+?) \|(.*)\|$", section("What is supported"), re.M)
    return {surface: (label, tested.strip()) for surface, label, tested in found[1:]}


class Guide(unittest.TestCase):
    def test_every_link_leads_somewhere(self) -> None:
        links = [link for link in LINK.findall(text()) if not link.startswith("https://")]
        self.assertGreater(len(links), 8)
        for link in links:
            with self.subTest(link=link):
                name, _, anchor = link.partition("#")
                target = (PAGE.parent / name).resolve() if name else PAGE
                self.assertTrue(target.is_file(), target)
                if anchor:
                    self.assertIn(anchor, anchors(target))

    def test_every_label_is_one_of_four_and_a_tested_one_has_versions(self) -> None:
        self.assertEqual(len(rows()), 6)
        for surface, (label, tested) in rows().items():
            with self.subTest(surface=surface):
                self.assertRegex(label, r"^(Tested on \d{4}-\d\d-\d\d$|Untested$|Not supported yet\b|Not supported\b)")
                if TESTED.match(label):
                    self.assertRegex(tested, r"`lane1`, .+ \d+\.\d+.*, Claude Code \d+\.\d+\.\d+, Linux")
                else:
                    self.assertEqual(tested, "")

    def test_only_a_claude_code_terminal_is_called_tested(self) -> None:
        for surface, (label, _tested) in rows().items():
            with self.subTest(surface=surface):
                if TESTED.match(label):
                    self.assertRegex(surface, r"^(VS Code|JetBrains) terminal, Claude Code$")
        self.assertIn("`lane2` and `lane3` were not run in an IDE terminal.", section("What is supported"))

    def test_both_limits_are_stated(self) -> None:
        limits = flat(section("Limits"))
        self.assertIn("The proof that a person typed an approval prevents accidents. "
                      "A hostile program can fake it.", limits)
        self.assertIn("Forge's hooks run on your machine. They do not stop a merge made another way, such as "
                      "one on GitHub's site. To stop that, protect `main` in your repo's GitHub settings.", limits)
        self.assertNotIn("1870", limits)

    def test_each_ide_has_its_steps_and_the_check(self) -> None:
        for ide in ("VS Code", "JetBrains"):
            with self.subTest(ide=ide):
                body = section(ide)
                for part in ("Open your project's folder", "type `lane1`", "[the check](#the-check)",
                             "**Settings:**", "**Know this:**"):
                    self.assertIn(part, body)
        self.assertIn('gh pr create --repo scratch-owner/scratch-repo --title test --body "Closes #1"',
                      section("The check"))
        self.assertIn("a refusal alone does not show that you are in a lane", flat(section("The check")))

    def test_the_launchers_hooks_are_claimed_for_claude_code_only(self) -> None:
        body = flat(section("What is enforced, and what is advice"))
        self.assertIn("in a Claude Code lane, the hooks that the launcher locks in", body)
        self.assertIn("For Codex the launcher locks in none.", body)
        registry = text(ROOT / "tools" / "lane" / "_agent_registry.sh")
        self.assertRegex(registry, r'AGENT_HOOK_SET=\(\n  \[claude\]="lane_hooks.json"\n  \[codex\]=""\n')

    def test_the_approvals_sentence_follows_the_table(self) -> None:
        self.assertIn("in a terminal that the table calls tested, typed approval lines work",
                      flat(section("What is enforced, and what is advice")))
        self.assertNotRegex(text(), r"(two|both)\s+tested")

    def test_the_five_moments_are_in_order(self) -> None:
        self.assertEqual(re.findall(r"^\d\. \*\*(.+?)\.\*\*", section("Five moments in a lane"), re.M),
                         ["Start a lane", "See lane status", "Read a refusal", "Answer an approval",
                          "Post a result"])

    def test_the_quickstart_leads_here(self) -> None:
        self.assertIn("](docs/ide.md)", quickstart())


class Retest(unittest.TestCase):
    def test_a_skipped_retest_changes_the_label(self) -> None:
        self.assertIn('A surface with no retest gets the label "Untested" and an empty last cell',
                      flat(text(ROOT / STEP)))

    def test_a_retest_covers_what_the_label_claims(self) -> None:
        self.assertIn("all five: a lane starts, it answers a message, a hook refuses the page's check, a typed "
                      "approval line is accepted, and a question waits for its answer", flat(text(ROOT / STEP)))

    def test_a_skipped_surface_is_asked_about_again(self) -> None:
        self.assertIn("each Claude Code terminal in the support table of `docs/ide.md`, whatever its label says now",
                      flat(text(ROOT / STEP)))

    def test_the_release_profile_has_the_step_and_the_page(self) -> None:
        profile = json.loads(text(ROOT / ".claude" / "release.config.json"))
        self.assertIn({"at": "before-gate", "title": "IDE retest", "file": STEP}, profile["steps"])
        self.assertIn("docs/ide.md", profile["docs"])


if __name__ == "__main__":
    unittest.main()
