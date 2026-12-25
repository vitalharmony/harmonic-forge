#!/usr/bin/env python3
"""CI skips the full check only for a push whose exact code already passed.

harmonic-forge#2146: the reuse step may answer "already passed" on a push to
`main` only, and an error, a timeout or no answer runs the full check.
"""
from __future__ import annotations

import re
import unittest
from pathlib import Path

WORKFLOW = Path(__file__).resolve().parents[2] / ".github" / "workflows" / "ci.yml"
GUARD = "if: steps.reuse.outputs.should_skip != 'true'"


def lines(block: str) -> list[str]:
    """The block's stripped lines, without comment lines."""
    found = (line.strip() for line in block.splitlines())
    return [line for line in found if line and not line.startswith("#")]


class Wiring(unittest.TestCase):
    def setUp(self):
        text = WORKFLOW.read_text(encoding="utf-8")
        head, body = text.split("    steps:\n", 1)
        self.head = lines(head)
        self.steps = [lines(step) for step in body.split("      - ")[1:]]

    def index(self, needle: str) -> int:
        found = [i for i, step in enumerate(self.steps) if any(needle in line for line in step)]
        self.assertEqual(len(found), 1, needle)
        return found[0]

    def step(self, needle: str) -> list[str]:
        return self.steps[self.index(needle)]

    def test_the_question_is_asked_on_a_push_only(self):
        self.assertIn("if: github.event_name == 'push'", self.step("id: reuse"))

    def test_an_error_or_a_timeout_cannot_fail_or_hold_the_job(self):
        step = self.step("id: reuse")
        self.assertIn("continue-on-error: true", step)
        self.assertIn("timeout-minutes: 2", step)

    def test_the_action_is_pinned_to_a_full_commit(self):
        uses = [line for line in self.step("id: reuse") if line.startswith("uses:")]
        self.assertEqual(len(uses), 1)
        self.assertRegex(uses[0], r"^uses: fkirc/skip-duplicate-actions@[0-9a-f]{40}( #.*)?$")

    def test_the_action_keeps_every_default(self):
        self.assertFalse([line for line in self.step("id: reuse") if re.match(r"with\b", line)])

    def test_the_full_check_is_skipped_only_on_a_yes(self):
        for needle in ("jdx/mise-action@", "mise run ci-check"):
            conditions = [line for line in self.step(needle) if line.startswith("if:")]
            self.assertEqual(conditions, [GUARD], needle)

    def test_the_question_comes_before_the_full_check(self):
        self.assertLess(self.index("id: reuse"), self.index("jdx/mise-action@"))
        self.assertLess(self.index("id: reuse"), self.index("mise run ci-check"))

    def test_the_token_can_only_read(self):
        start = self.head.index("permissions:")
        self.assertEqual(self.head[start + 1:self.head.index("jobs:")],
                         ["contents: read", "actions: read"])
        self.assertEqual(sum(line.startswith("permissions:") for line in self.head), 1)


if __name__ == "__main__":
    unittest.main()
