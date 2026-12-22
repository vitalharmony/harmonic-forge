#!/usr/bin/env python3
"""Tests for the cross-family call ledger (harmonic-forge#1756 operator D13)."""
import io
import json
import os
import sys
import tempfile
import unittest
from contextlib import redirect_stderr
from pathlib import Path
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parent))
import xf_ledger  # noqa: E402

HEAD = "a" * 40
OTHER = "b" * 40
DIFF = b"diff --git a/shared.txt b/shared.txt\n-old\n+resolved\n"
CLEAN = {"summary": "x", "findings": [], "assumptions": [{"verdict": "confirmed"}]}
REFUTED = {"summary": "x", "findings": [], "assumptions": [{"verdict": "refuted", "evidence": "l6"}]}


def finding(records):
    """A stand-in for preclose's records_finding: anything short of every
    assumption confirmed."""
    for record in records:
        report = record.get("report") or {}
        if report.get("findings") or any(a.get("verdict") != "confirmed"
                                         for a in report.get("assumptions") or [{}]):
            return "not clean"
    return None


class Ledger(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.root = Path(self.tmp.name) / "ledger"
        env = patch.dict(os.environ, {xf_ledger.ROOT_ENV: str(self.root)})
        env.start()
        self.addCleanup(env.stop)
        self.calls = 0

    def call(self, *, issue="F1756", head=HEAD, report=CLEAN, status="ok", brief=b"brief\n",
             call_id=None):
        self.calls += 1
        call_id = call_id or f"call-{self.calls}"
        work = Path(self.tmp.name) / f"work-{self.calls}"
        work.mkdir()
        envelope = work / "env.jsonl"
        record = {"family": "codex", "status": status, "report": report,
                  "binding": {"head_sha": head, "issue": issue or None, "call_id": call_id}}
        envelope.write_text(json.dumps(record) + "\n")
        (work / "brief.md").write_bytes(brief)
        return xf_ledger.record(envelope, work / "brief.md", issue)

    def blocking(self, issue="vitalharmony/harmonic-forge#1756", head=HEAD, diff=DIFF):
        return xf_ledger.blocking_read(issue, head, diff, finding)

    # -- record ---------------------------------------------------------

    def test_a_call_is_filed_under_its_issue_with_its_brief(self):
        path = self.call(brief=b"the brief")
        self.assertEqual(path, self.root / "vitalharmony__harmonic-forge__1756" / "call-1.jsonl")
        self.assertEqual(path.with_suffix(".brief").read_bytes(), b"the brief")
        self.assertEqual(json.loads(path.read_text())["binding"]["call_id"], "call-1")

    def test_a_qualified_key_and_a_prefix_key_share_a_folder(self):
        a = self.call(issue="F1756")
        b = self.call(issue="vitalharmony/harmonic-forge#1756")
        self.assertEqual(a.parent, b.parent)

    def test_no_readable_issue_is_unkeyed(self):
        for issue in ("", "not a key"):
            with self.subTest(issue=issue):
                self.assertEqual(self.call(issue=issue).parent.name, xf_ledger.UNKEYED)

    def test_no_call_id_or_an_unsafe_one_files_nothing(self):
        self.assertIsNone(self.call(call_id="../../escape"))
        work = Path(self.tmp.name) / "noid"
        work.mkdir()
        (work / "env.jsonl").write_text(json.dumps({"status": "ok", "binding": {}}) + "\n")
        (work / "brief.md").write_text("b")
        self.assertIsNone(xf_ledger.record(work / "env.jsonl", work / "brief.md", "F1756"))
        self.assertFalse(self.root.exists())

    def test_a_dev_null_brief_is_filed_zero_byte(self):
        # harmonic-forge#2069 AC3: abort_preflight passes /dev/null for a brief
        # it cannot use, so record() itself needs no fallback.
        work = Path(self.tmp.name) / "nobrief"
        work.mkdir()
        envelope = work / "env.jsonl"
        envelope.write_text(json.dumps({"status": "process-error",
                                        "binding": {"head_sha": HEAD, "call_id": "pre-1"}}) + "\n")
        path = xf_ledger.record(envelope, Path("/dev/null"), "F1756")
        self.assertEqual(path, self.root / "vitalharmony__harmonic-forge__1756" / "pre-1.jsonl")
        self.assertEqual(path.with_suffix(".brief").read_bytes(), b"")
        self.assertEqual(path.read_bytes(), envelope.read_bytes())
        read = list(xf_ledger.entries("F1756"))
        self.assertEqual([(p, b) for p, _r, b in read], [(path, b"")])
        self.assertIsNone(self.blocking(issue="F1756", diff=b""))

    def test_a_missing_brief_is_reported_not_filed(self):
        # Sticky-wicket PATCH 1: on the main path an unreadable brief is a
        # failed ledger write (one stderr line), as on main, never a silent
        # zero-byte entry.
        work = Path(self.tmp.name) / "gone"
        work.mkdir()
        envelope = work / "env.jsonl"
        envelope.write_text(json.dumps({"status": "ok", "report": CLEAN,
                                        "binding": {"head_sha": HEAD, "call_id": "main-1"}}) + "\n")
        for name, brief in (("missing", work / "absent.md"), ("directory", work)):
            with self.subTest(brief=name):
                err = io.StringIO()
                with redirect_stderr(err):
                    code = xf_ledger.main(["record", "--envelope", str(envelope), "--brief", str(brief),
                                           "--issue", "F1756"])
                self.assertEqual(code, 0)
                self.assertIn("ledger not written", err.getvalue())
                self.assertFalse((self.root / "vitalharmony__harmonic-forge__1756" / "main-1.jsonl").exists())

    def test_a_test_process_never_writes_the_real_ledger(self):
        with patch.object(xf_ledger, "_real_root", return_value=self.root):
            with self.assertRaises(RuntimeError):
                self.call()
        self.assertFalse(self.root.exists())

    def test_the_cli_never_fails(self):
        err = io.StringIO()
        with redirect_stderr(err):
            code = xf_ledger.main(["record", "--envelope", "/nonexistent/env", "--brief", "/x"])
        self.assertEqual(code, 0)
        self.assertIn("ledger not written", err.getvalue())

    # -- blocking_read ----------------------------------------------------

    def test_a_non_clean_read_of_this_head_blocks(self):
        self.call(report=REFUTED)
        self.assertIn("read this head", self.blocking() or "")

    def test_a_non_clean_read_whose_brief_carries_the_diff_blocks_at_any_head(self):
        self.call(head=OTHER, report=REFUTED, brief=b"preamble\n" + DIFF + b"tail\n")
        self.assertIn("read this resolution diff", self.blocking() or "")

    def test_clean_reads_never_block(self):
        self.call()
        self.call(head=OTHER, brief=DIFF)
        self.assertIsNone(self.blocking())

    def test_a_call_that_did_not_run_is_no_finding(self):
        for status in ("process-error", "envelope-error"):
            self.call(status=status, report=None)
        self.assertIsNone(self.blocking())

    def test_an_invalid_report_ran_and_blocks(self):
        """Post-verdict finding 4: the reviewer ran; its malformed reply is a finding."""
        self.call(status="invalid-report", report=None)
        self.assertIn("read this head", self.blocking() or "")

    def test_a_missing_or_unknown_status_is_read(self):
        """Rerun finding 3: D14 drops only process-error and envelope-error."""
        for status in (None, "surprise"):
            with self.subTest(status=status):
                self.root.mkdir(parents=True, exist_ok=True)
                for child in list(self.root.rglob("*")):
                    if child.is_file():
                        child.unlink()
                self.call(status=status, report=REFUTED)
                self.assertIn("read this head", self.blocking() or "")

    def test_a_line_separator_inside_a_string_is_valid_jsonl(self):
        """Rerun finding 2."""
        path = self.call(report=REFUTED)
        record = json.loads(path.read_text())
        record["note"] = "a\u2028b"
        path.write_text(json.dumps(record, ensure_ascii=False) + "\n")
        self.assertIn("read this head", self.blocking() or "")

    def test_an_incomplete_entry_or_unreadable_folder_raises(self):
        """Post-verdict finding 3."""
        path = self.call()
        path.with_suffix(".brief").unlink()
        with self.assertRaises(OSError):
            self.blocking()
        for text in ("", "null\n", '["x"]\n', '{"status": "ok"} null\n'):
            with self.subTest(text=text):
                path.with_suffix(".brief").write_bytes(b"b")
                path.write_text(text)
                with self.assertRaises(ValueError):
                    self.blocking()
        with patch.dict(os.environ, {xf_ledger.ROOT_ENV: "/dev/null"}):
            with self.assertRaises(OSError):
                self.blocking()

    def test_a_read_of_another_head_and_another_diff_never_blocks(self):
        self.call(head=OTHER, report=REFUTED, brief=b"some other diff")
        self.assertIsNone(self.blocking())

    def test_an_empty_diff_matches_no_brief(self):
        self.call(head=OTHER, report=REFUTED)
        self.assertIsNone(self.blocking(diff=b""))

    def test_another_issue_is_never_read_but_an_unkeyed_call_is(self):
        self.call(issue="F9999", report=REFUTED)
        self.assertIsNone(self.blocking())
        self.call(issue="", report=REFUTED)
        self.assertIn(xf_ledger.UNKEYED, self.blocking() or "")

    def test_an_unreadable_entry_raises(self):
        path = self.call()
        path.write_text("{not json")
        with self.assertRaises(ValueError):
            self.blocking()


if __name__ == "__main__":
    unittest.main()
