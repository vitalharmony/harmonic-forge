#!/usr/bin/env python3
"""harmonic-forge#1718: R-0238 trigger 6. A handoff that claims `Not a build:`
while its Affected Files table adds a file needs a pitch-inspection verdict,
whatever the issue's labels (AC1); every other handoff gets exactly today's
decision, and trigger 4's text is unchanged (AC2)."""
from __future__ import annotations

import sys
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE))

import pitch_receipt  # noqa: E402
from test_l1_post_handoff import post  # noqa: E402

REPO, ISSUE = "vitalharmony/harmonic-forge", 91718
NOT_A_BUILD = "Not a build: a fix inside the existing owner."
CANDIDATE = ("Candidate: somepkg — reject — does not fit\n"
             "Search: PyPI for config loaders")
HEADER = "| File | Lines | Change type |\n|---|---|---|\n"
# Escaped pipes sit in the first cell: split on every `|`, the third cell
# would read `Create` and a Modify-only table would be refused.
ESCAPED = "| tools/x/a.py `str \\| None \\| Create` | :10 | Modify — widen the type |\n"
CREATE_ROW = "| tools/x/new.py | — | Create — the new reader |\n"
NEW_LINES_ROW = "| tools/x/other.py | new | Add — the new reader |\n"
MODIFY_ROWS = ("| tools/x/old.py | :12-20 | Modify — reuse the reader |\n"
               "| tools/x/test_old.py | :40 | Add — one case |\n")


def handoff(external: str, affected: str) -> str:
    return (f"### Affected Files\n{HEADER}{affected}\n"
            f"### External Equivalents\n{external}\n"
            "### Root Cause / Entry Point\nfiller\n")


def raw_handoff(external: str, affected: str) -> str:
    """`handoff` without the leading table header, for fixtures that put
    something before the table."""
    return (f"### Affected Files\n{affected}\n"
            f"### External Equivalents\n{external}\n"
            "### Root Cause / Entry Point\nfiller\n")


class Base(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        patcher = patch.object(pitch_receipt, "receipt_dir", return_value=Path(self.tmp.name))
        patcher.start()
        self.addCleanup(patcher.stop)

    def refused(self, body: str) -> str:
        with self.assertRaises(SystemExit) as caught:
            post.validate_not_a_build_pitch(body, REPO, ISSUE)
        return str(caught.exception)

    def passes(self, body: str) -> None:
        post.validate_not_a_build_pitch(body, REPO, ISSUE)


class TriggerSixTests(Base):
    """AC1."""

    def test_not_a_build_with_a_create_row_needs_a_verdict(self) -> None:
        reason = self.refused(handoff(NOT_A_BUILD, ESCAPED + CREATE_ROW))
        self.assertIn("R-0238 trigger 6", reason)
        self.assertIn("no verdict is recorded", reason)
        self.assertIn(f"pitch_receipt.py record --repo {REPO} --issue {ISSUE}", reason)

    def test_a_lowercase_create_row_needs_a_verdict(self) -> None:
        self.refused(handoff(NOT_A_BUILD, "| tools/x/new.py | — | create — new |\n"))

    def test_not_a_build_with_a_new_lines_row_needs_a_verdict(self) -> None:
        reason = self.refused(handoff(NOT_A_BUILD, ESCAPED + NEW_LINES_ROW))
        self.assertIn("R-0238 trigger 6", reason)

    def test_a_bold_create_row_needs_a_verdict(self) -> None:
        """Mechanism A: emphasis around the change type is not a way past the check."""
        self.assertIn("no verdict is recorded",
                      self.refused(handoff(NOT_A_BUILD, "| tools/x/new.py | — | **Create** — r |\n")))
        self.assertIsNone(pitch_receipt.read(REPO, ISSUE))

    def test_an_inline_code_create_row_needs_a_verdict(self) -> None:
        self.assertIn("no verdict is recorded",
                      self.refused(handoff(NOT_A_BUILD, "| tools/x/new.py | — | `Create` — r |\n")))
        self.assertIsNone(pitch_receipt.read(REPO, ISSUE))

    def test_an_inline_code_new_lines_cell_needs_a_verdict(self) -> None:
        self.assertIn("no verdict is recorded",
                      self.refused(handoff(NOT_A_BUILD, "| tools/x/new.py | `new` | Add — r |\n")))
        self.assertIsNone(pitch_receipt.read(REPO, ISSUE))

    def test_a_proceed_verdict_lets_it_post(self) -> None:
        """Mechanism B: the same body is refused with no receipt first, so the
        pass below is the verdict's doing, not a missed detection."""
        body = handoff(NOT_A_BUILD, ESCAPED + CREATE_ROW)
        for verdict in ("PROCEED", "PROCEED_WITH_NAMED_CHANGES"):
            with self.subTest(verdict=verdict):
                pitch_receipt.receipt_path(REPO, ISSUE).unlink(missing_ok=True)
                self.assertIsNone(pitch_receipt.read(REPO, ISSUE))
                self.assertIn("no verdict is recorded", self.refused(body))
                pitch_receipt.record(REPO, ISSUE, verdict, check7="clear")
                self.passes(body)

    def test_a_reforge_verdict_still_refuses(self) -> None:
        pitch_receipt.record(REPO, ISSUE, "REFORGE", check7="trip")
        reason = self.refused(handoff(NOT_A_BUILD, CREATE_ROW))
        self.assertIn("REFORGE", reason)
        self.assertIn("R-0238 trigger 6", reason)
        self.assertIn("pitch_receipt.py record", reason)

    def test_a_consumed_verdict_refuses(self) -> None:
        pitch_receipt.record(REPO, ISSUE, "PROCEED", check7="clear")
        pitch_receipt.consume(REPO, ISSUE, "https://example.test/c/1")
        self.assertIn("no verdict is recorded", self.refused(handoff(NOT_A_BUILD, CREATE_ROW)))

    def test_a_create_row_in_a_second_table_needs_a_verdict(self) -> None:
        """Every visible table is read, not only the first (pass-2 mechanism A)."""
        self.assertIn("no verdict is recorded", self.refused(handoff(
            NOT_A_BUILD, ESCAPED + MODIFY_ROWS + "\n#### Tests\n" + HEADER + CREATE_ROW)))

    def test_a_create_table_after_a_commented_example_needs_a_verdict(self) -> None:
        self.assertIn("no verdict is recorded", self.refused(raw_handoff(
            NOT_A_BUILD, "<!--\n" + HEADER + MODIFY_ROWS + "-->\n\n" + HEADER + CREATE_ROW)))

    def test_a_commented_create_row_counts_as_a_row(self) -> None:
        """HTML comments are not stripped (#920, #1502): a commented Create row is
        a row, failing toward refusal."""
        self.assertIn("no verdict is recorded", self.refused(handoff(
            NOT_A_BUILD, ESCAPED + MODIFY_ROWS + "\n<!--\n" + CREATE_ROW + "-->\n")))

    def test_labels_are_not_read(self) -> None:
        """Whatever the labels: the check never asks for them."""
        with patch.object(post, "issue_labels", side_effect=AssertionError("labels read")):
            self.refused(handoff(NOT_A_BUILD, CREATE_ROW))


class TodaysDecisionTests(Base):
    """AC2."""

    def test_not_a_build_with_only_modify_rows_passes(self) -> None:
        self.passes(handoff(NOT_A_BUILD, ESCAPED + MODIFY_ROWS))

    def test_a_candidate_form_is_not_refused(self) -> None:
        self.passes(handoff(CANDIDATE, CREATE_ROW + NEW_LINES_ROW))

    def test_a_field_with_both_forms_is_not_read_as_not_a_build(self) -> None:
        """The form check refuses both forms together; trigger 6 adds nothing to it."""
        self.passes(handoff(f"{CANDIDATE}\n{NOT_A_BUILD}", CREATE_ROW))

    def test_a_create_word_in_the_file_cell_is_not_a_create_row(self) -> None:
        self.passes(handoff(NOT_A_BUILD, "| tools/x/create_thing.py | new-ish | Modify — x |\n"))

    def test_trigger_four_messages_are_unchanged(self) -> None:
        te = {"tooling-exception"}
        command = (f"python3 ~/harmonic-forge/tools/gh/pitch_receipt.py record --repo {REPO} "
                   f"--issue {ISSUE} --verdict <VERDICT> --check7 <clear|trip>")
        self.assertEqual(
            pitch_receipt.refusal(REPO, ISSUE, te),
            f"{REPO}#{ISSUE} is labeled tooling-exception, so R-0238 trigger 4 requires "
            f"pitch-inspection before this handoff posts, and no verdict is recorded. Run the "
            f"agent, then:\n  {command}")
        pitch_receipt.record(REPO, ISSUE, "REFORGE", check7="trip")
        self.assertEqual(
            pitch_receipt.refusal(REPO, ISSUE, te),
            f"pitch-inspection ruled REFORGE on {REPO}#{ISSUE}. Rework the design; a disputed "
            f"verdict goes to the operator (R-0239), and the ruling is recorded with:\n  {command}")
        self.assertIsNone(pitch_receipt.refusal(REPO, ISSUE, {"bug"}))

    # Row scope: every visible pipe-leading line counts; fenced and indented-code
    # examples are not visible. Each exclusion has a fixture only it excludes.

    def test_a_fenced_create_row_after_a_modify_only_table_passes(self) -> None:
        self.passes(handoff(NOT_A_BUILD, ESCAPED + MODIFY_ROWS
                            + "\nFor example:\n```\n" + CREATE_ROW + "```\n"))

    def test_a_fenced_create_row_before_a_modify_only_table_passes(self) -> None:
        self.passes(raw_handoff(NOT_A_BUILD, "For example:\n```\n" + CREATE_ROW + "```\n\n"
                                + HEADER + ESCAPED + MODIFY_ROWS))

    def test_an_indented_code_create_row_before_a_modify_only_table_passes(self) -> None:
        self.passes(raw_handoff(NOT_A_BUILD, "For example:\n\n    " + CREATE_ROW + "\n"
                                + HEADER + ESCAPED + MODIFY_ROWS))

    def test_a_prose_line_with_pipes_is_not_a_row(self) -> None:
        self.passes(f"### Affected Files\nsee a | b | Create — x\n\n{HEADER}{MODIFY_ROWS}\n"
                    f"### External Equivalents\n{NOT_A_BUILD}\n")


if __name__ == "__main__":
    unittest.main()
