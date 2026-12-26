#!/usr/bin/env python3
"""The Quickstart an adopter can follow, and the page it leads to (harmonic-forge#2143)."""
from __future__ import annotations

import re
import sys
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(Path(__file__).resolve().parent))

from doctor import MIN_PYTHON  # noqa: E402
from doctor_forge_checks import MIN_BASH  # noqa: E402

PAGE = ROOT / "docs" / "first-ticket.md"
CLONE = "git clone https://github.com/vitalharmony/harmonic-forge.git ~/harmonic-forge"
LINK = re.compile(r"\]\(([^)\s]+)\)")


def quickstart() -> str:
    text = (ROOT / "README.md").read_text(encoding="utf-8")
    section = re.search(r"^## Quickstart\n(.*?)^\*\*Onboarding a repo for Lane 3", text, re.M | re.S)
    if section is None:
        raise AssertionError("README has no Quickstart section")
    return section.group(1)


def anchors(path: Path) -> set[str]:
    """GitHub's anchor for each heading: lowercase, no punctuation, spaces to hyphens."""
    text = re.sub(r"^```.*?^```", "", path.read_text(encoding="utf-8"), flags=re.M | re.S)
    return {re.sub(r"[^\w\- ]", "", title.strip().lower()).replace(" ", "-")
            for title in re.findall(r"^#+ (.+)$", text, re.M)}


class Quickstart(unittest.TestCase):
    def test_the_steps_declare_link_and_verify(self) -> None:
        steps = re.search(r"^```bash\n(.*?)^```", quickstart(), re.M | re.S).group(1)
        commands = [line for line in steps.splitlines() if line and not line.startswith("#")]
        sync = "python3 ~/harmonic-forge/sync_rules.py"
        self.assertEqual(commands, [
            CLONE, "cd /path/to/your-project", f"{sync} --project .",
            "python3 ~/harmonic-forge/tools/onboard/doctor.py",
            "echo 'skills = [\"verification-gate\"]' > .claude/platform-skills.toml",
            f"{sync} --project .", f"{sync} --project . --verify",
            f"{sync} --pull", f"{sync} --project ."])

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
        self.assertIn("| %d.%d or later | the hooks" % MIN_PYTHON, text)
        self.assertIn("| %d.%d or later | the lane launchers" % MIN_BASH, text)
        self.assertIn(f"Claude Code {floors['claude']} or later, Codex {floors['codex']} or later", text)

    def test_it_leads_to_the_first_ticket_page(self) -> None:
        self.assertIn("](docs/first-ticket.md)", quickstart())
        self.assertIn("](3-lane-protocol.md)", quickstart())
        self.assertTrue(PAGE.is_file())


class FirstTicket(unittest.TestCase):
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
