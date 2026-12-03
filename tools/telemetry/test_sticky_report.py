#!/usr/bin/env python3
"""Tests for the sticky-wicket convergence report (harmonic-forge#1735 AC5)."""
from __future__ import annotations

import json
import os
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE))

import emit  # noqa: E402
import sticky_events as se  # noqa: E402
import sticky_report as report  # noqa: E402
from test_sticky_events import c, gate, verdict, WHERE  # noqa: E402


def c4():
    return c(2, "## Sticky-wicket verdict — H2324\n\n**Finding:** Not thrashing.")

try:
    import duckdb  # noqa: F401
    HAVE_DUCKDB = True
except ImportError:
    HAVE_DUCKDB = False


@unittest.skipUnless(HAVE_DUCKDB, "duckdb not installed")
class ReportTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.store = Path(tmp.name)
        env = mock.patch.dict(os.environ, {emit.STORE_ENV: tmp.name})
        env.start()
        self.addCleanup(env.stop)

    def write(self, comments, receipt=None, **where):
        events = se.thread_events(comments, receipt=receipt, **{**WHERE, **where})
        self.assertFalse(emit.emit(events)["rejected"])

    def derive(self, split=None):
        rows, malformed = report.read_events(self.store)
        self.assertEqual(malformed, 0)
        out = report.derive(rows, split)
        return {k: [dict(zip(c, r)) for r in rs] for k, (c, rs) in out.items()}

    def test_per_issue_and_per_invocation(self):
        # FAIL FAIL V1 FAIL FAIL FAIL V2 FAIL PASS
        self.write([gate(1), gate(2), verdict(3), gate(4), gate(5), gate(6), verdict(7),
                    gate(8), gate(9, "PASS")])
        out = self.derive()
        issue = out["s1_sticky_convergence"][0]
        self.assertEqual((issue["invocations"], issue["repeat_fires"], issue["pre_verdict_rounds"],
                          issue["rounds_after_first_verdict"], issue["converged"]),
                         (2, 1, 2, 4, True))
        self.assertEqual(issue["open_tail_at_last_verdict"], 3)
        invs = out["s1_sticky_invocations"]
        self.assertEqual([(i["invocation_n"], i["open_tail"], i["rounds_after"], i["lag_rounds"])
                          for i in invs], [(1, 2, 3, 0), (2, 3, 1, 1)])
        self.assertEqual(issue["hours_first_fail_to_pass"], 8.0)

    def test_split_at_labels_two_periods(self):
        """Kill check 7: dropping the split leaves one period."""
        self.write([gate(1), gate(2), verdict(3)], issue=7)
        self.write([gate(30), gate(31), verdict(32)], issue=8)
        periods = {row["issue"]: row["period"] for row in self.derive("2026-11-02T00:00:00Z")
                   ["s1_sticky_convergence"]}
        self.assertEqual(periods, {7: "before", 8: "after"})
        self.assertEqual({row["period"] for row in self.derive()["s1_sticky_convergence"]}, {"all"})

    def test_a_thread_and_an_advisory_verdict_for_one_comment_count_once(self):
        """Kill check 11."""
        self.write([gate(1), gate(2), verdict(3)])
        emit.emit([{"ts": "2026-11-01T05:00:00Z", "source": "advisory", "repo": WHERE["repo"],
                    "issue": 7, "account": WHERE["account"], "org": WHERE["org"],
                    "actor": "advisory:sticky-wicket", "event_type": "sticky.verdict",
                    "subject_kind": "comment", "subject_id": "sticky-receipt:3", "provenance": "manual",
                    "attrs": {"comment_id": "3", "verdict": "PATCH", "through": "2", "family": "claude",
                              "invocation_n": 1}}])
        self.assertEqual(self.derive()["s1_sticky_convergence"][0]["invocations"], 1)

    def test_an_advisory_verdict_the_extractor_has_not_read_is_counted(self):
        self.write([gate(1), gate(2)])
        emit.emit([{"ts": "2026-11-01T05:00:00Z", "source": "advisory", "repo": WHERE["repo"],
                    "issue": 7, "account": WHERE["account"], "org": WHERE["org"],
                    "actor": "advisory:sticky-wicket", "event_type": "sticky.verdict",
                    "subject_kind": "comment", "subject_id": "sticky-receipt:5", "provenance": "manual",
                    "attrs": {"comment_id": "5", "verdict": "PATCH", "through": "2", "family": "claude",
                              "invocation_n": 1}}])
        self.assertEqual(self.derive()["s1_sticky_convergence"][0]["invocations"], 1)

    def test_the_newest_extractor_version_wins(self):
        self.write([gate(1), gate(2), verdict(3)])
        stale = [{**e, "extractor_version": "threads-5",
                  "subject_id": e["subject_id"].replace(se.eras.EXTRACTOR_VERSION, "threads-5")}
                 for e in se.thread_events([gate(1), gate(2), gate(3), verdict(4)], **WHERE)]
        emit.emit(stale)
        self.assertEqual(self.derive()["s1_sticky_convergence"][0]["pre_verdict_rounds"], 2)

    def test_a_renumbered_invocation_never_lingers_at_an_older_version(self):
        """An older version's `verdict:1` on a comment that the newer version
        numbers 2 is dropped with its whole reading, even when that older
        reading is written AFTER the newer one and carries no snapshot (main's
        daily extractor running after a newer extraction). Dropping the
        newest-version filter keeps it."""
        self.write([gate(1), c4(), gate(3), verdict(5)])
        stale = []
        for e in se.thread_events([gate(1), gate(2), gate(3), verdict(5)], **WHERE):
            attrs = {k: v for k, v in e["attrs"].items() if k not in ("snapshot", "extracted_at")}
            stale.append({**e, "attrs": attrs, "extractor_version": "threads-5",
                          "subject_id": e["subject_id"].replace(se.eras.EXTRACTOR_VERSION, "threads-5")})
        emit.emit(stale)
        self.assertEqual(self.derive()["s1_sticky_convergence"][0]["invocations"], 2)

    def test_the_split_is_the_commits_utc_instant(self):
        """Pass-1 finding: a commit made at 20:14 -08:00 splits at 04:14Z, so a
        verdict at 23:00Z the day before is 'before'. Passing git's %cI (local
        offset) to the view's naive cast labels it 'after'."""
        import subprocess  # noqa: PLC0415
        import tempfile as _t  # noqa: PLC0415
        repo = Path(_t.mkdtemp(dir=self.store))
        env = {**os.environ, "GIT_COMMITTER_DATE": "2026-12-02T20:14:08-08:00",
               "GIT_AUTHOR_DATE": "2026-12-02T20:14:08-08:00"}
        for argv in (["git", "init", "-q"], ["git", "-c", "user.name=t", "-c", "user.email=t@t",
                                             "commit", "-q", "--allow-empty", "-m", "m"]):
            subprocess.run(argv, cwd=repo, env=env, check=True, capture_output=True)
        split = report.commit_time("HEAD", cwd=repo)
        self.assertEqual(split, "2026-12-03T04:14:08Z")
        late = [c(1, gate(1)["body"]), c(2, gate(2)["body"]), c(3, verdict(3)["body"])]
        for comment, at in zip(late, ("2026-12-02T21:00:00Z", "2026-12-02T22:00:00Z", "2026-12-02T23:00:00Z")):
            comment["created_at"] = comment["updated_at"] = at
        self.write(late)
        self.assertEqual(self.derive(split)["s1_sticky_convergence"][0]["period"], "before")

    def test_a_deleted_and_reposted_verdict_is_counted_once(self):
        """Pass-1 finding: same-version re-extraction keeps only the newest
        snapshot, so verdict 10 deleted and reposted as 11 is one invocation."""
        self.write([gate(1), gate(2), verdict(10)])
        self.write([gate(1), gate(2), verdict(11), gate(12), gate(13), verdict(14), gate(15, "PASS")])
        issue = self.derive()["s1_sticky_convergence"][0]
        self.assertEqual((issue["invocations"], issue["repeat_fires"]), (2, 1))

    def test_an_edited_verdict_reads_its_new_word(self):
        self.write([gate(1), gate(2), verdict(3, "PATCH")])
        edited = verdict(3, "REFORGE")
        edited["updated_at"] = "2026-11-02T00:00:00Z"
        self.write([gate(1), gate(2), edited])
        invs = self.derive()["s1_sticky_invocations"]
        self.assertEqual([i["verdict"] for i in invs], ["REFORGE"])

    def test_an_advisory_verdict_joins_its_own_epochs_due(self):
        """Pass-1 finding: the view numbers verdicts in thread order, so an
        advisory carrying invocation_n=1 (a legacy receipt's count) for the
        thread's second verdict joins epoch 2's due, not epoch 1's."""
        self.write([gate(1), gate(2), verdict(3), gate(4), gate(5)])
        emit.emit([{"ts": "2026-11-01T06:00:00Z", "source": "advisory", "repo": WHERE["repo"],
                    "issue": 7, "account": WHERE["account"], "org": WHERE["org"],
                    "actor": "advisory:sticky-wicket", "event_type": "sticky.verdict",
                    "subject_kind": "comment", "subject_id": "sticky-receipt:6", "provenance": "manual",
                    "attrs": {"comment_id": "6", "verdict": "PATCH", "through": "5", "family": "claude",
                              "invocation_n": 1}}])
        invs = self.derive()["s1_sticky_invocations"]
        second = [i for i in invs if i["verdict_comment_id"] == 6][0]
        self.assertEqual((second["invocation_n"], second["due_comment_id"], second["lag_rounds"]), (2, 5, 0))

    def test_commit_time_resolves_a_real_sha(self):
        """Live probe 2: `git show -s --format=%cI` on this checkout's HEAD."""
        stamp = report.commit_time("HEAD", cwd=HERE)
        self.assertRegex(stamp, r"^\d{4}-\d\d-\d\dT")


if __name__ == "__main__":
    unittest.main()
