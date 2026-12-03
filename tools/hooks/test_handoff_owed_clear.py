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
FOOTER = ("<!-- l1-post v1; kind=handoff; plan-first=false; sha=abc1234; "
          "body-sha256=" + "0" * 64 + "; checks=body-validation,tier-set -->")
sys.path.insert(0, str(Path(__file__).resolve().parent.parent / "gh"))
import l1_post  # noqa: E402
#: A posted handoff: every heading l1_post requires, then its footer.
HANDOFF = ("## Handoff: x\n\n"
           + "".join(f"### {h}\ncontent for {h}\n\n" for h in l1_post.HANDOFF_HEADINGS)
           + FOOTER)


def child_env() -> dict:
    """The environment a test hands a child process: the child has no unittest
    loaded, so the test marker goes down explicitly (reforge pass-1 survivor 5)."""
    return {**os.environ, handoff_owed.TESTING_ENV: "1"}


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

    def test_the_tolerance_is_exactly_fifteen_minutes(self):
        """Reforge pass-2 survivor (sticky-wicket PATCH): AC1's tolerance is
        strictly more than 15 minutes, pinned at its own boundary. The
        records sit at 10:00:00Z."""
        for created in ("2026-11-29T09:45:01Z", "2026-11-29T09:45:00Z"):
            with self.subTest(created=created):
                code, message = handoff_owed.clear(KEY, "stale", read=_issue(created=created))
                self.assertEqual(code, 1, message)
                self.assertIn("not stale", message)
                self.assertEqual(self.owed(), 2)
        code, message = handoff_owed.clear(KEY, "stale",
                                           read=_issue(created="2026-11-29T09:44:59Z"))
        self.assertEqual(code, 0, message)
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
        # A full handoff body above each lookalike, so only the footer match
        # decides (since RF3 a bare body would refuse on its own).
        footer = HANDOFF.splitlines()[-1]
        above = HANDOFF[:HANDOFF.rfind(footer)]
        for body in (above + "   " + footer,
                     above + "<!-- l1-post v1; kind=handoff; plan-first=false; sha=abc",
                     above + "<!-- l1-post v1; kind=handoff; plan-first=false; sha=abc -->"):
            with self.subTest(body=body):
                code, message = handoff_owed.clear(KEY, "stale", read=_issue(comments=[body]))
                self.assertEqual(code, 1)
                self.assertIn("not stale", message)
                self.assertEqual(self.owed(), 2)

    def test_rf3_a_footer_without_a_handoff_body_is_not_a_posted_handoff(self):
        """Reforge pass-1 survivor 3: the exact footer alone, or under a body
        missing l1_post's required headings, discharges nothing."""
        for body in (FOOTER, "\n\n" + FOOTER + "\n", "## Handoff\n\nbody\n\n" + FOOTER):
            with self.subTest(body=body):
                code, message = handoff_owed.clear(KEY, "stale", read=_issue(comments=[body]))
                self.assertEqual(code, 1, message)
                self.assertIn("not stale", message)
                self.assertEqual(self.owed(), 2)

    def test_rf3_a_full_handoff_body_with_its_footer_is_posted(self):
        code, message = handoff_owed.clear(KEY, "stale", read=_issue(comments=[HANDOFF]))
        self.assertEqual(code, 0, message)
        self.assertIn("posted handoff", message)

    def test_the_message_shows_both_timestamps(self):
        code, message = handoff_owed.clear(KEY, "stale", read=_issue())
        self.assertEqual(code, 1)
        self.assertIn("created_at 2026-11-29T09:59:55Z", message)
        self.assertIn("recorded_at 2026-11-29T10:00:00Z", message)


class ReoweRecordIsNeverJudgedByTheTolerance(_Store):
    """harmonic-forge#1680 pass-2 survivor 1 (sticky-wicket PATCH, operator
    D142): `ui_grant.py record` re-owes an awaiting-ui-grant handoff long after
    the issue was created, tagged with `REOWE_ROUTE`. The stale clear never reads
    that lateness as staleness; a closed issue or a posted handoff still clears."""

    OLD = "2026-11-28T08:00:00Z"  # created a day before the records

    def tag(self, key="filer") -> None:
        handoff_owed.record(REPO, 2615, "u", key=key, now=RECORDED,
                            route={"kind": handoff_owed.REOWE_ROUTE, "grant": "g"})

    def test_s1c_a_re_owed_record_on_an_old_open_issue_is_not_stale(self):
        for keys in (("filer", "other"), ("filer",)):  # all tagged, and mixed
            with self.subTest(tagged=keys):
                handoff_owed.record(REPO, 2615, "u", key="other", now=RECORDED)  # untagged
                for k in keys:
                    self.tag(k)
                code, message = handoff_owed.clear(KEY, "stale", read=_issue(created=self.OLD))
                self.assertEqual(code, 1, message)
                self.assertIn("not stale", message)
                self.assertIn("re-owed by the UI plan grant", message)
                self.assertEqual(self.owed(), 2)

    def test_s1c_the_untagged_control_is_stale(self):
        """The same old issue with no tag clears: the tag is what decides."""
        code, message = handoff_owed.clear(KEY, "stale", read=_issue(created=self.OLD))
        self.assertEqual(code, 0, message)

    def test_s1d_a_closed_issue_still_clears_a_re_owed_record(self):
        self.tag()
        code, message = handoff_owed.clear(KEY, "stale",
                                           read=_issue(state="closed", created=self.OLD))
        self.assertEqual(code, 0, message)
        self.assertIn("the issue is closed", message)
        self.assertEqual(self.owed(), 0)

    def test_s1e_a_posted_handoff_still_clears_a_re_owed_record(self):
        self.tag()
        code, message = handoff_owed.clear(KEY, "stale",
                                           read=_issue(created=self.OLD, comments=[HANDOFF]))
        self.assertEqual(code, 0, message)
        self.assertIn("the issue already carries a posted handoff", message)
        self.assertNotIn("re-owed by the UI plan grant", message)
        self.assertEqual(self.owed(), 0)

    def test_s1e_the_real_reader_fetches_comments_for_a_re_owed_record(self):
        """`read_issue` skips the comments only when the metadata alone is stale;
        with the tolerance off for a re-owe, an old open issue's comments are read."""
        self.tag()
        calls: list[list[str]] = []

        def gh_json(argv, repo, end):
            calls.append(argv)
            if "comments" in argv[-1]:
                return [[{"body": "chatter"}]], ""
            return {"state": "open", "created_at": self.OLD}, ""

        with mock.patch.object(handoff_owed, "_gh_json", side_effect=gh_json):
            code, message = handoff_owed.clear(KEY, "stale")
        self.assertEqual(code, 1, message)
        self.assertEqual(len(calls), 2)

    def test_a_re_owed_record_names_the_handoff_post(self):
        route = {"kind": handoff_owed.REOWE_ROUTE, "grant": "g"}
        self.assertIn("l1-post", handoff_owed.discharge_command(REPO, 2615, route))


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

    def test_rf2_an_argparse_rejection_logs_its_key_and_reason(self):
        """Reforge pass-1 survivor 2: the refusal line names what was asked."""
        for argv in (["clear", "--key", KEY, "--reason", "bogus"],
                     ["clear", f"--key={KEY}", "--reason=bogus"]):
            with self.subTest(argv=argv):
                (self.root / "handoff_owed.log").unlink(missing_ok=True)
                with mock.patch("sys.stderr"), self.assertRaises(SystemExit):
                    handoff_owed.main(argv)
                [line] = self.log()
                self.assertEqual((line["key"], line["reason"]), (KEY, "bogus"))

    def test_rf1_an_unwritable_log_refuses_and_keeps_the_record(self):
        """Reforge pass-1 survivor 1: the log is the audit trail of an
        irreversible removal, so a log that cannot be written refuses first."""
        (self.root / "handoff_owed.log").mkdir()  # opening it to append fails
        for reason, said, read in (("stale", None, _issue(state="closed")),
                                   ("unreadable", "\"drop it\"", UNREADABLE)):
            with self.subTest(reason=reason):
                code, message = handoff_owed.clear(KEY, reason, said, read=read)
                self.assertEqual(code, 1, message)
                self.assertIn("cannot be written", message)
                self.assertEqual(self.owed(), 2)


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

    def test_rf4_the_quote_is_recorded_as_unverified(self):
        """Reforge pass-1 survivor 4, AC3b: under the good-faith threat model
        the quote is the audit trail, not proof, and both the message and the
        log line say so rather than presenting it as checked authorization."""
        code, message = handoff_owed.clear(KEY, "unreadable", self.SAID, read=UNREADABLE)
        self.assertEqual(code, 0, message)
        self.assertIn("unverified quote", message)
        self.assertIn(self.SAID, message)
        [line] = self.log()
        self.assertIs(line["operator_said_verified"], False)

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


class RF5TestMarkerReachesEveryDestination(unittest.TestCase):
    """Reforge pass-1 survivor 5: a log redirect nested under the real store is
    refused, and a child process a test spawns carries the test marker."""

    def setUp(self) -> None:
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.real = Path(tmp.name) / "handoff_owed"
        self.real.mkdir()
        nested = self.real / "nested" / "handoff_owed"
        for name, value in (("REAL_OWED_DIR", self.real), ("OWED_DIR", nested)):
            patcher = mock.patch.object(handoff_owed, name, value)
            patcher.start()
            self.addCleanup(patcher.stop)

    def test_a_log_nested_under_the_real_store_is_never_written(self):
        self.assertFalse(handoff_owed._log({"verdict": "refused"}))
        self.assertFalse((self.real / "nested" / "handoff_owed.log").exists())

    def test_a_spawned_child_sees_the_test_marker(self):
        import subprocess
        probe = ("import sys; sys.path.insert(0, sys.argv[1]); import handoff_owed; "
                 "print(handoff_owed._refuses_real_store())")
        result = subprocess.run([sys.executable, "-c", probe, str(Path(__file__).resolve().parent)],
                                capture_output=True, text=True, env=child_env(), check=False)
        self.assertEqual(result.stdout.strip(), "True", result.stderr)


if __name__ == "__main__":
    unittest.main()
