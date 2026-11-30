"""harmonic-forge#1691 AC3, AC3b and AC5: the sanctioned `clear`, its log,
and the store's refusal of a test process pointed at the real path.

Every test redirects `OWED_DIR` into a temp directory and passes (or patches)
the issue reader, so none reaches the network or the operator's store."""
from __future__ import annotations

import calendar
import json
import os
import sys
import tempfile
import time
import unittest
from pathlib import Path
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parent))
import handoff_owed  # noqa: E402

REPO = "vitalharmony/hrse"
KEY = "vitalharmony/hrse#2615"
RECORDED = calendar.timegm(time.strptime("2026-11-29T10:00:00Z", "%Y-%m-%dT%H:%M:%SZ"))
HANDOFF = ("## Handoff\n\n<!-- l1-post v1; kind=handoff; plan-first=false; sha=abc1234; "
           "body-sha256=" + "0" * 64 + "; checks=body-validation,tier-set -->")


def _issue(state="open", created="2026-11-29T09:59:55Z", comments=()):
    return lambda repo, issue, timeout, **_kw: (
        {"state": state, "created_at": created, "comments": list(comments)}, "")


UNREADABLE = lambda repo, issue, timeout: (None, "`gh api` exited 1 (HTTP 404)")  # noqa: E731


class _Store(unittest.TestCase):
    def setUp(self) -> None:
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)
        patcher = mock.patch.object(handoff_owed, "OWED_DIR", self.root / "handoff_owed")
        patcher.start()
        self.addCleanup(patcher.stop)
        handoff_owed.record(REPO, 2615, "u", key="filer", now=RECORDED)
        handoff_owed.record(REPO, 2615, "u", key="other", now=RECORDED)

    def log(self) -> list[dict]:
        path = self.root / "handoff_owed.log"
        if not path.exists():
            return []
        return [json.loads(line) for line in path.read_text(encoding="utf-8").splitlines()]

    def owed(self) -> int:
        return len(handoff_owed.outstanding("filer")) + len(handoff_owed.outstanding("other"))


class AC3CheckedClear(_Store):
    def test_a_stale_record_is_cleared_from_every_session_and_logged(self):
        code, message = handoff_owed.clear(KEY, "stale", read=_issue(state="closed"))
        self.assertEqual(code, 0, message)
        self.assertEqual(self.owed(), 0)
        [line] = self.log()
        self.assertEqual(line["verdict"], "cleared")
        self.assertEqual((line["key"], line["reason"]), (KEY, "stale"))
        self.assertIn("closed", line["detail"])
        self.assertIn("time", line)
        self.assertIn("session", line)

    def test_a_genuine_open_record_is_refused_naming_why(self):
        code, message = handoff_owed.clear(KEY, "stale", read=_issue())
        self.assertEqual(code, 1)
        self.assertIn("not stale", message)
        self.assertIn("open", message)
        self.assertEqual(self.owed(), 2)
        self.assertEqual(self.log()[-1]["verdict"], "refused")

    def test_a_failed_read_refuses_and_names_the_unreadable_form(self):
        code, message = handoff_owed.clear(KEY, "stale", read=UNREADABLE)
        self.assertEqual(code, 1)
        self.assertIn("--reason unreadable", message)
        self.assertEqual(self.owed(), 2)

    def test_the_short_key_form_and_a_missing_record(self):
        import batch_auth
        with mock.patch.object(batch_auth, "REPO_PREFIXES", {REPO: "H"}):
            code, _ = handoff_owed.clear("hrse#2615", "stale", read=_issue(state="closed"))
            self.assertEqual(code, 0)
            code, message = handoff_owed.clear("hrse#9", "stale", read=_issue(state="closed"))
            self.assertEqual(code, 1)
            self.assertIn("no owed-handoff record", message)
            code, message = handoff_owed.clear("nosuch#9", "stale", read=_issue(state="closed"))
            self.assertIn("is not owner/repo#N", message)

    def test_the_cli_runs_the_check(self):
        with mock.patch.object(handoff_owed, "read_issue",
                               side_effect=_issue(comments=[HANDOFF])):
            with mock.patch("sys.stdout"):
                self.assertEqual(handoff_owed.main(
                    ["clear", "--key", KEY, "--reason", "stale"]), 0)
        self.assertEqual(self.owed(), 0)


class StalenessMovedToClear(_Store):
    """The reforge (D62) moved the staleness rules from the Stop hook onto
    `clear`: the tolerance, a failed or raising read, the exact footer, and
    the accepted clock-skew residual (P2-1) shown to whoever clears."""

    def test_an_issue_created_beyond_the_tolerance_clears(self):
        code, message = handoff_owed.clear(KEY, "stale", read=_issue(created="2026-11-29T09:40:00Z"))
        self.assertEqual(code, 0, message)
        self.assertIn("20 min before the record", message)
        self.assertEqual(self.owed(), 0)

    def test_a_raising_or_empty_reader_clears_nothing(self):
        def boom(repo, issue, timeout):
            raise RuntimeError("offline")
        for reader in (boom, lambda r, i, t: ({}, ""), lambda r, i, t: (None, "")):
            with self.subTest(reader=reader):
                code, message = handoff_owed.clear(KEY, "stale", read=reader)
                self.assertEqual(code, 1)
                self.assertIn("could not be read", message)
                self.assertEqual(self.owed(), 2)

    def test_a_footer_lookalike_is_not_a_posted_handoff(self):
        footer = HANDOFF.splitlines()[-1]
        for body in ("x\n   " + footer, "x\n<!-- l1-post v1; kind=handoff; plan-first=false; sha=abc",
                     "x\n<!-- l1-post v1; kind=handoff; plan-first=false; sha=abc -->"):
            with self.subTest(body=body):
                code, message = handoff_owed.clear(KEY, "stale", read=_issue(comments=[body]))
                self.assertEqual(code, 1)
                self.assertIn("not stale", message)
                self.assertEqual(self.owed(), 2)

    def test_the_message_shows_both_timestamps(self):
        code, message = handoff_owed.clear(KEY, "stale", read=_issue())
        self.assertEqual(code, 1)
        self.assertIn("created_at 2026-11-29T09:59:55Z", message)
        self.assertIn("recorded_at 2026-11-29T10:00:00Z", message)


class ClearLogOrdering(_Store):
    """P2-8: `cleared` is logged only after the removal succeeded, and an
    argparse rejection is logged like any other refusal."""

    def test_a_failed_removal_never_logs_cleared(self):
        with mock.patch.object(handoff_owed, "discharge", return_value=-1):
            code, _message = handoff_owed.clear(KEY, "stale", read=_issue(state="closed"))
        self.assertEqual(code, 1)
        verdicts = [line["verdict"] for line in self.log()]
        self.assertNotIn("cleared", verdicts)
        self.assertEqual(verdicts, ["clear-failed"])

    def test_an_argparse_rejection_is_logged(self):
        with mock.patch("sys.stderr"), self.assertRaises(SystemExit):
            handoff_owed.main(["clear", "--key", KEY, "--reason", "bogus"])
        [line] = self.log()
        self.assertEqual(line["verdict"], "refused")
        self.assertIn("usage:", line["detail"])


class AC3bUnreadableClear(_Store):
    SAID = "\"drop the 2615 record, the read 404s\""

    def test_an_unreadable_issue_clears_with_the_quoted_authorization(self):
        code, message = handoff_owed.clear(KEY, "unreadable", self.SAID, read=UNREADABLE)
        self.assertEqual(code, 0, message)
        self.assertEqual(self.owed(), 0)
        [line] = self.log()
        self.assertEqual(line["verdict"], "cleared")
        self.assertEqual(line["operator_said"], self.SAID)
        self.assertIn("404", line["read_error"])

    def test_a_readable_issue_refuses_and_names_the_checked_form(self):
        code, message = handoff_owed.clear(KEY, "unreadable", self.SAID,
                                           read=_issue(state="closed"))
        self.assertEqual(code, 1)
        self.assertIn("--reason stale", message)
        self.assertEqual(self.owed(), 2)

    def test_an_empty_authorization_is_refused(self):
        for said in ("", "   ", None):
            with self.subTest(said=said):
                code, message = handoff_owed.clear(KEY, "unreadable", said, read=UNREADABLE)
                self.assertEqual(code, 1)
                self.assertIn("--operator-said", message)
                self.assertEqual(self.owed(), 2)


class AC5RealStoreGuard(unittest.TestCase):
    """A test run whose redirect is gone leaves the real store untouched."""

    def setUp(self) -> None:
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        # A fake "real" store: the test patches BOTH globals to one path,
        # which is exactly a test that lost its OWED_DIR redirect.
        self.real = Path(tmp.name) / "handoff_owed"
        self.real.mkdir()
        self.old = self.real / "ancient.json"
        self.old.write_text(json.dumps([{"repo": REPO, "issue": 1}]), encoding="utf-8")
        past = time.time() - (handoff_owed.PRUNE_AFTER_DAYS + 1) * 86400
        os.utime(self.old, (past, past))
        for name in ("REAL_OWED_DIR", "OWED_DIR"):
            patcher = mock.patch.object(handoff_owed, name, self.real)
            patcher.start()
            self.addCleanup(patcher.stop)

    def test_record_without_the_redirect_writes_nothing(self):
        self.assertFalse(handoff_owed.record(REPO, 2615, "u", key="operator"))
        self.assertEqual(sorted(p.name for p in self.real.iterdir()), ["ancient.json"])

    def test_record_without_the_redirect_never_prunes(self):
        with mock.patch.object(handoff_owed, "prune") as prune:
            handoff_owed.record(REPO, 2615, "u", key="operator")
        prune.assert_not_called()
        self.assertTrue(self.old.exists())

    def test_prune_without_the_redirect_removes_nothing(self):
        """P2-7: `prune` refuses the real store like every other writer."""
        handoff_owed.prune()
        self.assertTrue(self.old.exists())

    def test_discharge_and_clear_without_the_redirect_change_nothing(self):
        before = self.old.read_text(encoding="utf-8")
        self.assertEqual(handoff_owed.discharge(REPO, 1), -1)
        self.assertEqual(self.old.read_text(encoding="utf-8"), before)
        handoff_owed.clear(f"{REPO}#1", "stale", read=_issue(state="closed"))
        self.assertEqual(self.old.read_text(encoding="utf-8"), before)
        self.assertFalse((self.real.parent / "handoff_owed.log").exists())


if __name__ == "__main__":
    unittest.main()
