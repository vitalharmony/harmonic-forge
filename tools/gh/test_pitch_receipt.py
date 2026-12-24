#!/usr/bin/env python3
"""harmonic-forge#838 AC3/AC7: pitch-inspection receipts for Tooling Exception
handoffs, and l1_post's refusal without one."""
from __future__ import annotations

import contextlib
import io
import json
import sys
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE))

import pitch_receipt  # noqa: E402
from test_l1_post_handoff import post  # noqa: E402

REPO, ISSUE = "vitalharmony/harmonic-forge", 9838
TE = {"tooling", "tooling-exception"}


class ReceiptTests(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        patcher = patch.object(pitch_receipt, "receipt_dir", return_value=Path(self.tmp.name))
        patcher.start()
        self.addCleanup(patcher.stop)

    def test_unlabeled_issue_needs_no_receipt(self) -> None:
        self.assertIsNone(pitch_receipt.refusal(REPO, ISSUE, {"bug"}))

    def test_labeled_issue_without_a_receipt_is_refused_with_the_command(self) -> None:
        reason = pitch_receipt.refusal(REPO, ISSUE, TE)
        self.assertIn("pitch_receipt.py record", reason)
        self.assertIn("trigger 4", reason)

    def test_proceed_verdicts_allow_posting(self) -> None:
        for verdict in ("PROCEED", "PROCEED_WITH_NAMED_CHANGES"):
            pitch_receipt.record(REPO, ISSUE, verdict, check7="clear")
            self.assertIsNone(pitch_receipt.refusal(REPO, ISSUE, TE))

    def test_reforge_refuses_until_a_new_verdict_is_recorded(self) -> None:
        pitch_receipt.record(REPO, ISSUE, "REFORGE", check7="trip")
        self.assertIn("REFORGE", pitch_receipt.refusal(REPO, ISSUE, TE))
        pitch_receipt.record(REPO, ISSUE, "PROCEED", check7="clear")
        self.assertIsNone(pitch_receipt.refusal(REPO, ISSUE, TE))

    def test_waiver_needs_the_operators_reason_and_stores_it(self) -> None:
        with self.assertRaises(SystemExit):
            pitch_receipt.record(REPO, ISSUE, "WAIVED", check7="clear")
        pitch_receipt.record(REPO, ISSUE, "WAIVED", reason="operator: 'waive it, Codex Lane 1'", check7="clear")
        self.assertIsNone(pitch_receipt.refusal(REPO, ISSUE, TE))
        self.assertIn("operator", pitch_receipt.read(REPO, ISSUE)["reason"])

    def _cli(self, *args: str) -> tuple[int, str]:
        err = io.StringIO()
        argv = ["pitch_receipt.py", "record", "--repo", REPO, "--issue", str(ISSUE), *args]
        with patch.object(sys, "argv", argv), contextlib.redirect_stderr(err), \
                contextlib.redirect_stdout(io.StringIO()):
            try:
                pitch_receipt.main()
            except SystemExit as exc:
                return (exc.code if isinstance(exc.code, int) else 1), f"{exc.code}\n{err.getvalue()}"
        return 0, err.getvalue()

    def test_a_tripped_check_7_never_records_as_a_pass(self) -> None:
        """harmonic-forge#1193 AC4, replaying harmonic-forge#1291's recorded verdict."""
        for verdict in ("PROCEED_WITH_NAMED_CHANGES", "PROCEED"):
            with self.subTest(verdict=verdict):
                code, message = self._cli("--verdict", verdict, "--check7", "trip")
                self.assertNotEqual(code, 0)
                self.assertIn("cannot be recorded with --check7 trip", message)
                self.assertIsNone(pitch_receipt.read(REPO, ISSUE))

    def test_a_refused_trip_leaves_the_stored_receipt_alone(self) -> None:
        pitch_receipt.record(REPO, ISSUE, "REFORGE", check7="trip")
        before = pitch_receipt.receipt_path(REPO, ISSUE).read_bytes()
        self.assertNotEqual(self._cli("--verdict", "PROCEED", "--check7", "trip")[0], 0)
        self.assertEqual(pitch_receipt.receipt_path(REPO, ISSUE).read_bytes(), before)

    def test_check7_is_required_and_bounded(self) -> None:  # harmonic-forge#1193 AC5
        for extra in ((), ("--check7", "maybe")):
            with self.subTest(extra=extra):
                code, message = self._cli("--verdict", "PROCEED", *extra)
                self.assertNotEqual(code, 0)
                self.assertIn("--check7", message)
                self.assertIsNone(pitch_receipt.read(REPO, ISSUE))
        with self.assertRaises(SystemExit):
            pitch_receipt.record(REPO, ISSUE, "PROCEED", check7="maybe")

    def test_a_stored_receipt_without_check7_is_no_receipt(self) -> None:  # harmonic-forge#1193 AC5
        pitch_receipt.record(REPO, ISSUE, "PROCEED", check7="clear")
        path = pitch_receipt.receipt_path(REPO, ISSUE)
        for value in (None, "maybe"):
            with self.subTest(value=value):
                stored = {**json.loads(path.read_text(encoding="utf-8")), "check7": value}
                if value is None:
                    del stored["check7"]
                path.write_text(json.dumps(stored), encoding="utf-8")
                reason = pitch_receipt.refusal(REPO, ISSUE, TE)
                self.assertIn("no verdict is recorded", reason)
                self.assertIn("--check7 <clear|trip>", reason)

    def test_a_trip_records_with_reforge_or_the_operators_waiver(self) -> None:  # harmonic-forge#1193 AC6
        self.assertEqual(self._cli("--verdict", "REFORGE", "--check7", "trip")[0], 0)
        self.assertIn("ruled REFORGE", pitch_receipt.refusal(REPO, ISSUE, TE))
        self.assertNotEqual(self._cli("--verdict", "WAIVED", "--check7", "trip")[0], 0)
        self.assertEqual(self._cli("--verdict", "WAIVED", "--check7", "trip",
                                   "--reason", "operator: 'build it'")[0], 0)
        self.assertIsNone(pitch_receipt.refusal(REPO, ISSUE, TE))
        self.assertEqual(pitch_receipt.read(REPO, ISSUE)["check7"], "trip")

    def test_corrupt_receipt_fails_closed(self) -> None:
        pitch_receipt.receipt_path(REPO, ISSUE).write_text("{not json", encoding="utf-8")
        self.assertIsNotNone(pitch_receipt.refusal(REPO, ISSUE, TE))

    def test_a_posted_handoff_consumes_the_verdict(self) -> None:
        """F838 preclose pass 1: a redesigned second handoff needs a fresh review."""
        pitch_receipt.record(REPO, ISSUE, "PROCEED", check7="clear")
        pitch_receipt.consume(REPO, ISSUE, "https://example.test/c/1")
        self.assertIn("no verdict is recorded", pitch_receipt.refusal(REPO, ISSUE, TE))
        pitch_receipt.record(REPO, ISSUE, "PROCEED", check7="clear")
        self.assertIsNone(pitch_receipt.refusal(REPO, ISSUE, TE))

    def test_a_receipt_naming_another_issue_is_refused(self) -> None:
        pitch_receipt.record("other/repo", 999, "WAIVED", reason="operator: x", check7="clear")
        pitch_receipt.receipt_path("other/repo", 999).replace(pitch_receipt.receipt_path(REPO, ISSUE))
        self.assertIsNotNone(pitch_receipt.refusal(REPO, ISSUE, TE))

    def test_receipt_is_bound_to_the_issue_not_another(self) -> None:
        pitch_receipt.record(REPO, ISSUE + 1, "PROCEED", check7="clear")
        self.assertIsNotNone(pitch_receipt.refusal(REPO, ISSUE, TE))


class L1PostTests(unittest.TestCase):
    """The label is read live at post time: a label added after the draft still
    triggers the check (the handoff's TC6 hard case)."""

    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        patcher = patch.object(pitch_receipt, "receipt_dir", return_value=Path(self.tmp.name))
        patcher.start()
        self.addCleanup(patcher.stop)

    def test_label_read_at_post_time_refuses_without_a_receipt(self) -> None:
        with patch.object(post, "issue_labels", return_value=TE), \
                self.assertRaises(SystemExit):
            post.validate_pitch_inspected(REPO, ISSUE)

    def test_label_read_at_post_time_passes_with_a_receipt(self) -> None:
        pitch_receipt.record(REPO, ISSUE, "PROCEED", check7="clear")
        with patch.object(post, "issue_labels", return_value=TE):
            post.validate_pitch_inspected(REPO, ISSUE)

    def test_posting_a_handoff_consumes_the_verdict(self) -> None:
        pitch_receipt.record(REPO, ISSUE, "PROCEED", check7="clear")
        with patch.object(post, "world_checks", return_value=([], [])), \
                patch.object(post, "comment_body", return_value=("https://example.test/c/2", 2)), \
                patch.object(post, "write_receipt"), \
                patch.object(post, "_discharge_handoff_owed"), \
                patch.object(post, "validate_sticky_wicket"):
            post.post_kind(REPO, ISSUE, "handoff", "body", "a" * 40, "b", plan_first=False)
        self.assertEqual(pitch_receipt.read(REPO, ISSUE)["consumed_by"], "https://example.test/c/2")

    def test_unlabeled_issue_posts_without_a_receipt(self) -> None:
        with patch.object(post, "issue_labels", return_value={"feature"}):
            post.validate_pitch_inspected(REPO, ISSUE)


if __name__ == "__main__":
    unittest.main()
