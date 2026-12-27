#!/usr/bin/env python3
"""The Quickstart an adopter can follow, and the page it leads to (harmonic-forge#2143)."""
from __future__ import annotations

import os
import re
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT / "tools" / "onboard"))
import adopter_test  # noqa: E402
import app_install  # noqa: E402

README = ROOT / "README.md"
PAGE = ROOT / "docs" / "first-ticket.md"
NAMES = "[ -f .claude/platform-skills.toml ] || echo 'skills = [\"verification-gate\"]' > .claude/platform-skills.toml"
SETTINGS = ("mkdir -p ~/.config/harmonic-forge",
            "[ -f ~/.config/harmonic-forge/instance.toml ] || echo 'lane_hook_overlay = \"none\"' "
            "> ~/.config/harmonic-forge/instance.toml")
CLONE = "git clone https://github.com/vitalharmony/harmonic-forge.git ~/harmonic-forge"
LINK = re.compile(r"\]\(([^)\s]+)\)")


def quickstart() -> str:
    return adopter_test.quickstart(README.read_text(encoding="utf-8"))


def anchors(path: Path) -> set[str]:
    """GitHub's anchor for each heading: lowercase, no punctuation, spaces to hyphens."""
    text = re.sub(r"^```.*?^```", "", path.read_text(encoding="utf-8"), flags=re.M | re.S)
    return {re.sub(r"[^\w\- ]", "", title.strip().lower()).replace(" ", "-")
            for title in re.findall(r"^#+ (.+)$", text, re.M)}


class Quickstart(unittest.TestCase):
    def test_the_steps_declare_link_and_verify(self) -> None:
        steps = adopter_test.steps(README.read_text(encoding="utf-8"))
        commands = [line for line in steps.splitlines() if line and not line.startswith("#")]
        sync = "python3 ~/harmonic-forge/sync_rules.py"
        self.assertEqual(commands, [
            CLONE, "cd /path/to/your-project", f"{sync} --project .", *SETTINGS,
            'export PATH="$HOME/.local/bin:$PATH"',
            "python3 ~/harmonic-forge/tools/onboard/app_install.py --prefix PREFIX",
            "python3 ~/harmonic-forge/tools/onboard/doctor.py",
            NAMES,
            f"{sync} --project .", f"{sync} --project . --verify",
            f"{sync} --pull", f"{sync} --project ."])

    def test_a_comment_cannot_swallow_the_commands_after_it(self) -> None:
        """Pasted into an interactive zsh, the macOS default, a comment line is read as a command."""
        steps = adopter_test.steps(README.read_text(encoding="utf-8"))
        comments = [line for line in steps.splitlines() if line.startswith("#")]
        self.assertGreater(len(comments), 5)
        for line in comments:
            with self.subTest(line):
                self.assertNotRegex(line, r"['\"`\\$<>|&{}]")

    def test_no_flag_that_a_clone_loses_and_no_operators_folder(self) -> None:
        text = quickstart()
        self.assertNotIn("--skill", text)
        self.assertNotIn("Harmonic_Projects", text)
        self.assertNotIn("vitalharmony", text.replace(CLONE, ""))

    def test_the_versions_are_the_ones_the_code_checks(self) -> None:
        text = quickstart()
        registry = (ROOT / "tools/lane/_agent_registry.sh").read_text(encoding="utf-8")
        floors = dict(re.findall(r'\[(\w+)\]="([^"]+)"', re.search(
            r"AGENT_VERSION_MIN=\((.*?)\n\)", registry, re.S).group(1)))
        # Every floor the onboarding code checks, so a new one fails here until it has a row.
        minimums = {}
        for path in (ROOT / "tools/onboard").glob("*.py"):
            if not path.name.startswith("test_"):
                minimums.update(re.findall(r"^MIN_(\w+) = \((\d+, \d+)\)", path.read_text(encoding="utf-8"), re.M))
        self.assertEqual(set(minimums), {"PYTHON", "BASH", "GIT"})
        for name, row in (("PYTHON", "`python3`, first on `PATH`"), ("GIT", "`git`"),
                          ("BASH", "`bash`, first on `PATH`")):
            self.assertIn(f"| {row} | {minimums[name].replace(', ', '.')} or later |", text)
        # The launchers' `mapfile -d` is what needs bash 4.4.
        self.assertEqual(minimums["BASH"], "4, 4")
        self.assertIn("mapfile -d", (ROOT / "tools/lane/_lane_forge_root.sh").read_text(encoding="utf-8"))
        self.assertIn(f"Claude Code {floors['claude']} or later, Codex {floors['codex']} or later", text)

    def test_every_page_names_the_platforms_the_test_covers(self) -> None:
        for page in (README, ROOT / "harmonic-forge.md"):
            with self.subTest(page.name):
                text = page.read_text(encoding="utf-8")
                self.assertIn("Linux, macOS and WSL2.", text)
                self.assertNotIn("macOS and Linux", text)
        self.assertIn("brew install bash coreutils", quickstart())

    def test_every_tool_has_a_row(self) -> None:
        rows = re.findall(r"^\| (.+?) \| .+? \| .+? \|$", quickstart(), re.M)[1:]
        self.assertEqual([re.sub(r"[`\[\]]|\(http\S+\)|,.*| \(.*", "", row).split(":")[0] for row in rows],
                         ["git", "python3", "mise", "bash", "GNU coreutils", "GitHub CLI", "An agent CLI"])

    def test_a_file_that_is_already_there_is_kept(self) -> None:
        for line in (NAMES, SETTINGS[1]):
            with self.subTest(line), tempfile.TemporaryDirectory() as tmp:
                target = Path(tmp) / line.split()[2].removeprefix("~/")
                target.parent.mkdir(parents=True)
                for before in (None, "kept = 1\n"):
                    if before:
                        target.write_text(before, encoding="utf-8")
                    subprocess.run(["bash", "-ec", line], cwd=tmp, env={**os.environ, "HOME": tmp}, check=True)
                    self.assertEqual(target.read_text(encoding="utf-8"), before or line.split("'")[1] + "\n")

    def test_only_the_list_and_the_installers_files_are_committed(self) -> None:
        text = " ".join(quickstart().split())
        self.assertIn(f"commit only `.claude/platform-skills.toml`, `{app_install.CONFIG}`, `{app_install.SLOT}` "
                      "and each `CLAUDE.md` or `AGENTS.md` that the installer added a section to", text)
        self.assertEqual({Path(name).name for name in app_install.ENTRYPOINTS}, {"CLAUDE.md", "AGENTS.md"})
        self.assertIn("do not commit them", text)
        self.assertIn("Push them to `main` before the first ticket: the lane worktrees come from `origin/main`.", text)

    def test_each_checkout_is_linked_on_its_own(self) -> None:
        text = " ".join(quickstart().split())
        self.assertIn("run `sync_rules.py --project .` in every clone and worktree, each lane's folder included", text)
        self.assertIn("Steps 2 and 3 are for a checkout that was never linked", text)
        page = " ".join(PAGE.read_text(encoding="utf-8").split())
        self.assertIn("Each folder needs its own links", page)

    def test_it_leads_to_the_first_ticket_page(self) -> None:
        self.assertIn("](docs/first-ticket.md)", quickstart())
        self.assertIn("](3-lane-protocol.md)", quickstart())
        self.assertTrue(PAGE.is_file())


class FirstTicket(unittest.TestCase):
    def test_it_names_what_the_reader_still_owes(self) -> None:
        text = " ".join(PAGE.read_text(encoding="utf-8").split())
        self.assertIn("The Quickstart installs the launchers and creates the folders for Lanes 2 and 3.", text)
        self.assertIn("separately authorize the run", text)

    def test_every_link_leads_somewhere(self) -> None:
        links = LINK.findall(PAGE.read_text(encoding="utf-8"))
        self.assertGreater(len(links), 10)
        for link in links:
            with self.subTest(link=link):
                name, _, anchor = link.partition("#")
                target = (PAGE.parent / name).resolve()
                self.assertTrue(target.is_file(), target)
                if anchor:
                    self.assertIn(anchor, anchors(target))

    def test_every_step_links_to_its_source(self) -> None:
        steps = re.split(r"^## (?=\d\. )", PAGE.read_text(encoding="utf-8"), flags=re.M)
        self.assertEqual(len(steps), 6)
        rows = re.findall(r"^\| \d\. .*$", steps[0], re.M)
        self.assertEqual(len(rows), 5)
        for row in rows:
            self.assertRegex(row, r"\]\(\.\./[^)]+#[^)]+\)")


if __name__ == "__main__":
    unittest.main()
