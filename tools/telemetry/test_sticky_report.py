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
        """As extract_threads does: pass the store's current marker."""
        at = {**WHERE, **where}
        current = se.newest_markers(self.store).get((at["repo"], at["issue"]))
        events = se.thread_events(comments, receipt=receipt, current_snapshot=current, **at)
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
        newest-version filter keeps it. The stale rows carry the current
        snapshot digest (the digest is content-only, so an older version's
        reading can share it), so the snapshot filter alone cannot drop them."""
        self.write([gate(1), c4(), gate(3), verdict(5)])
        current = se.newest_markers(self.store)[(WHERE["repo"], WHERE["issue"])]
        stale = []
        for e in se.thread_events([gate(1), gate(2), gate(3), verdict(5)], **WHERE):
            if e["event_type"] == "sticky.snapshot":
                continue
            attrs = {**e["attrs"], "snapshot": current}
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

    def test_a_thread_back_to_an_earlier_state_reads_as_it_now_is(self):
        """Sticky-wicket PATCH: A, then A with FAIL 4, then A again (FAIL 4
        deleted). The third extraction's events dedupe, but its marker is
        new, so the deleted round is not counted. Choosing the snapshot by
        the events' own extracted_at counts it (rounds_after_first_verdict 1)."""
        a = [gate(1), gate(2), verdict(3)]
        with mock.patch.object(se.eras, "_now", return_value="2026-11-05T00:00:01Z"):
            self.write(a)
        with mock.patch.object(se.eras, "_now", return_value="2026-11-05T00:00:02Z"):
            self.write(a + [gate(4)])
        with mock.patch.object(se.eras, "_now", return_value="2026-11-05T00:00:03Z"):
            self.write(a)
        issue = self.derive()["s1_sticky_convergence"][0]
        self.assertEqual(issue["rounds_after_first_verdict"], 0)

    def test_a_thread_with_no_sticky_events_left_reads_empty(self):
        """The marker is written even when the thread has no sticky events,
        so an emptied thread is no longer reported."""
        with mock.patch.object(se.eras, "_now", return_value="2026-11-05T00:00:01Z"):
            self.write([gate(1), gate(2), verdict(3)])
        with mock.patch.object(se.eras, "_now", return_value="2026-11-05T00:00:02Z"):
            self.write([c(1, "## Note\n\nnothing here")])
        self.assertEqual(self.derive()["s1_sticky_convergence"], [])

    def test_a_thread_never_sticky_writes_no_marker(self):
        """No earlier reading to replace: nothing is written."""
        events = se.thread_events([c(1, "## Note\n\nnothing here")], **WHERE)
        self.assertEqual(events, [])

    def test_an_unchanged_thread_writes_no_second_marker(self):
        """The store's current marker names this snapshot: no new marker."""
        with mock.patch.object(se.eras, "_now", return_value="2026-11-05T00:00:01Z"):
            self.write([gate(1), gate(2), verdict(3)])
        current = se.newest_markers(self.store)[(WHERE["repo"], WHERE["issue"])]
        with mock.patch.object(se.eras, "_now", return_value="2026-11-05T00:00:02Z"):
            again = se.thread_events([gate(1), gate(2), verdict(3)], current_snapshot=current,
                                     **WHERE)
        self.assertNotIn("sticky.snapshot", [e["event_type"] for e in again])

    def test_an_undecodable_store_file_never_aborts_the_marker_scan(self):
        """Post-verdict finding: invalid UTF-8 in one partition is skipped,
        and the marker in a readable partition is still found."""
        self.write([gate(1), gate(2), verdict(3)])
        bad = self.store / "events" / "bad.jsonl"
        bad.parent.mkdir(parents=True, exist_ok=True)
        bad.write_bytes(b"\xff\xfe not utf-8\n")
        self.assertIn((WHERE["repo"], WHERE["issue"]), se.newest_markers(self.store))

    def test_a_malformed_marker_never_aborts_the_marker_scan(self):
        """Post-verdict finding: a marker whose issue is not an integer is
        skipped, and a well-formed marker is still found."""
        self.write([gate(1), gate(2), verdict(3)])
        bad = self.store / "events" / "malformed.jsonl"
        bad.parent.mkdir(parents=True, exist_ok=True)
        bad.write_text(json.dumps({"event_type": "sticky.snapshot", "repo": WHERE["repo"],
                                   "issue": [7], "extractor_version": se.eras.EXTRACTOR_VERSION,
                                   "attrs": {"snapshot": "x", "extracted_at": "9"}}) + "\n")
        self.assertIn((WHERE["repo"], WHERE["issue"]), se.newest_markers(self.store))

    def test_only_thread_verdicts_are_counted(self):
        """Sticky-wicket PATCH: a sticky.verdict from any other source (the
        retired advisory) is never an invocation."""
        self.write([gate(1), gate(2), verdict(3)])
        stray = dict(se.thread_events([gate(1), gate(2), verdict(9)], **WHERE)[-2])
        self.assertEqual(stray["event_type"], "sticky.verdict")
        current = se.newest_markers(self.store)[(WHERE["repo"], WHERE["issue"])]
        stray = {**stray, "source": "advisory", "attrs": {**stray["attrs"], "snapshot": current}}
        emit.emit([stray])
        self.assertEqual(self.derive()["s1_sticky_convergence"][0]["invocations"], 1)

    def test_commit_time_resolves_a_real_sha(self):
        """Live probe 2: `git show -s --format=%cI` on this checkout's HEAD."""
        stamp = report.commit_time("HEAD", cwd=HERE)
        self.assertRegex(stamp, r"^\d{4}-\d\d-\d\dT")


if __name__ == "__main__":
    unittest.main()
