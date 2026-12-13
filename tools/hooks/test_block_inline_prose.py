#!/usr/bin/env python3
"""Tests for block_inline_prose.py (harmonic-forge#266)."""

import unittest
from unittest.mock import patch

import block_inline_prose as hook


def denied(command: str) -> bool:
    return hook.decision(command).get("hookSpecificOutput", {}).get("permissionDecision") == "deny"


class CommitFormsMovedToLint(unittest.TestCase):
    """harmonic-forge#1292: the `git commit -m` forms are the command lint's
    (`tools/precheck/lint.py` rules 3 and 4, tested in `test_lint.py`)."""

    def test_commit_forms_are_not_this_hooks(self):
        self.assertEqual(hook.decision('git commit -m "a\nb"'), {})
        self.assertEqual(hook.decision('git commit -m "release $(date +%Y)"'), {})


class GhPrTests(unittest.TestCase):
    def test_long_inline_body_is_denied(self):
        body = "x" * 400
        self.assertTrue(denied(f'gh pr create --title t --body "{body}"'))

    def test_multiline_body_is_denied(self):
        self.assertTrue(denied('gh pr create --title t --body "line one\nline two"'))

    def test_backtick_body_is_the_lints(self):
        """harmonic-forge#1292: a double-quoted backtick is lint rule 3's; a
        single-quoted one is literal."""
        self.assertFalse(denied("gh pr create --title t --body 'see `ls` output'"))

    def test_body_file_is_allowed(self):
        self.assertFalse(denied("gh pr create --title t --body-file /tmp/body.md"))

    def test_short_plain_body_is_allowed(self):
        self.assertFalse(denied('gh pr create --title t --body "trivial docs fix"'))

    def test_pr_edit_is_covered_too(self):
        self.assertTrue(denied('gh pr edit 12 --body "see the log\nfor detail"'))

    def test_unrelated_gh_commands_untouched(self):
        self.assertFalse(denied("gh pr list --json number"))
        self.assertFalse(denied("gh api repos/o/r/issues --paginate"))


class SafetyTests(unittest.TestCase):
    def test_unparseable_command_fails_open(self):
        """This guard protects prose quality, not safety. Wedging every Bash
        call over an unparseable command would be far worse than one ugly
        commit message."""
        with patch.object(hook, "command_segments", side_effect=ValueError("boom")):
            self.assertFalse(denied('gh pr create --title t --body "a\nb"'))

    def test_escape_hatch(self):
        self.assertTrue(denied('gh pr create --title t --body "a\nb"'))
        with patch.dict("os.environ", {"ALLOW_INLINE_PROSE": "1"}):
            self.assertFalse(denied('gh pr create --title t --body "a\nb"'))

    def test_empty_and_non_string_commands(self):
        self.assertEqual(hook.decision(""), {})
        self.assertEqual(hook.decision(None), {})

    def test_denial_message_names_the_fix(self):
        out = hook.decision('gh pr create --title t --body "a\nb"')
        reason = out["hookSpecificOutput"]["permissionDecisionReason"]
        self.assertIn("--body-file", reason, "a deny must state the alternative, not just refuse")


if __name__ == "__main__":
    unittest.main()
