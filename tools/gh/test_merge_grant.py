#!/usr/bin/env python3
"""merge_grant.py (harmonic-forge#2242): the merge grant's record, and `sync`.

The grant files are real ones, written by `batch_auth` and `release_grant` in a
temporary folder. Only `gh` is a stand-in: it keeps the comments posted to it.
Run: `python3 tools/gh/test_merge_grant.py`.
"""
from __future__ import annotations

import contextlib
import io
import json
import os
import subprocess
import sys
import tempfile
import unittest
from datetime import datetime, timedelta, timezone
from pathlib import Path
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parent))

import merge_grant as g

ba, rg = g.batch_auth, g.release_grant
NOW = datetime(2026, 12, 27, 12, tzinfo=timezone.utc)
STAMP = "2026-12-27T10:00:00Z"
KEY, HEAD, OTHER = "F7", "a" * 40, "b" * 40
GRANTED, EXPIRES, PAST = (NOW - timedelta(hours=1)).isoformat(), (NOW + timedelta(hours=11)).isoformat(), \
    (NOW - timedelta(minutes=1)).isoformat()


def comment(number: int, body: str, updated: str = STAMP) -> dict:
    return {"id": number, "created_at": STAMP, "updated_at": updated, "body": body}


def grant(number: int, by: str = g.BATCH, expires: str = EXPIRES, head: str = g.ANY_HEAD, **kw) -> dict:
    return comment(number, g.grant_body(KEY, by, GRANTED, expires, head), **kw)


def ended(number: int, by: str = g.BATCH) -> dict:
    return comment(number, g.ended_body(KEY, by, GRANTED, NOW.isoformat()))


class CoversTests(unittest.TestCase):
    def refused(self, text: str, *comments: dict, head: str = HEAD) -> None:
        why = g.covers(list(comments), KEY, head, NOW)
        self.assertIsNotNone(why, "a grant was accepted")
        self.assertIn(text, why)
        self.assertIsNone(g.live_until(list(comments), KEY, head, NOW))

    def accepted(self, *comments: dict, head: str = HEAD) -> None:
        self.assertIsNone(g.covers(list(comments), KEY, head, NOW))

    def test_a_live_grant_covers_any_head(self):
        for head in (HEAD, OTHER):
            self.accepted(grant(1), head=head)
        self.assertEqual(g.live_until([grant(1)], KEY, HEAD, NOW), EXPIRES)

    def test_the_record_is_the_one_the_handoff_fixed(self):
        first, *_, last = g.grant_body("F2242", "batch", "A", "B").split("\n")
        self.assertEqual(first, "## Merge grant — F2242")
        self.assertEqual(last, "<!-- merge-grant key=F2242 by=batch granted_at=A expires_at=B head=any -->")
        first, *_, last = g.ended_body("F2242", "batch", "A", "B").split("\n")
        self.assertEqual(first, "## Merge grant ended — F2242")
        self.assertEqual(last, "<!-- merge-grant-ended key=F2242 by=batch granted_at=A ended_at=B -->")

    def test_no_record_says_so(self):
        self.refused(g.NO_RECORD)
        self.refused(g.NO_RECORD, comment(1, "BATCH F7"))

    def test_an_expired_grant_does_not_count(self):
        self.refused("batch grant expired at", grant(1, expires=PAST))
        self.refused("batch grant expired at", grant(1, expires=NOW.isoformat()))

    def test_a_grant_for_another_head_does_not_count(self):
        self.accepted(grant(1, "release-0.5", head=HEAD))
        self.refused(f"release-0.5 grant is for head {OTHER[:12]}", grant(1, "release-0.5", head=OTHER))

    def test_an_edited_grant_does_not_count(self):
        self.refused("record was edited", grant(1, updated="2026-12-27T11:00:00Z"))
        self.refused("record was edited", {**grant(1), "updated_at": None})

    def test_an_ended_grant_does_not_count(self):
        self.refused("batch grant ended at", grant(1), ended(2))

    def test_a_new_grant_after_an_ended_one_counts(self):
        self.accepted(ended(1), grant(2))

    def test_the_newest_record_decides_and_an_older_live_one_is_never_used(self):
        self.refused("expired at", grant(1), grant(2, expires=PAST))
        self.refused("was edited", grant(1), grant(2, updated="2026-12-27T11:00:00Z"))
        self.refused("cannot be read", grant(1), comment(2, g.heading(KEY) + "\n\nno marker"))
        # By id, not by the order of the list.
        self.refused("expired at", grant(2, expires=PAST), grant(1))

    def test_batch_and_a_release_never_cancel_each_other(self):
        self.accepted(grant(1), ended(2, "release-0.5"))
        self.accepted(grant(1, "release-0.5", head=HEAD), ended(2))
        self.refused("batch grant ended at", ended(1), ended(2, "release-0.5"))
        self.refused("release-0.5 grant ended at", ended(1), ended(2, "release-0.5"))

    def test_only_a_release_grant_is_a_release_grant(self):
        """harmonic-forge#2327: the question `covers` cannot answer."""
        release = grant(1, "release-0.5", head=HEAD)
        unreadable = comment(3, g.heading(KEY) + "\n\nno marker")
        for want, name, comments in (
                (True, "alone", [release]),
                (True, "beside a live batch grant", [release, grant(2)]),
                (True, "beside an ended batch grant", [release, ended(2)]),
                (True, "beside another version's ended grant", [ended(1, "release-0.4"), {**release, "id": 2}]),
                (True, "newer than an unreadable record", [unreadable, {**release, "id": 4}]),
                (False, "none", []),
                (False, "a batch grant only", [grant(1)]),
                (False, "another head", [grant(1, "release-0.5", head=OTHER)]),
                (False, "expired", [grant(1, "release-0.5", PAST, HEAD)]),
                (False, "an older live one", [release, grant(2, "release-0.5", PAST, HEAD)]),
                (False, "edited", [grant(1, "release-0.5", head=HEAD, updated="2026-12-27T11:00:00Z")]),
                (False, "ended", [release, ended(2, "release-0.5")]),
                (False, "a newer unreadable record", [release, unreadable]),
                (False, "another key", [comment(1, g.grant_body("F70", "release-0.5", GRANTED, EXPIRES, HEAD))])):
            with self.subTest(name):
                self.assertIs(g.release_covers(comments, KEY, HEAD, NOW), want)

    def test_another_keys_grant_does_not_count(self):
        other = comment(1, g.grant_body("F70", g.BATCH, GRANTED, EXPIRES))
        self.refused(g.NO_RECORD, other)
        # The heading names this key, the marker another.
        self.refused("cannot be read", comment(1, other["body"].replace("Merge grant — F70", "Merge grant — F7")))

    def test_a_time_that_does_not_parse_is_a_refusal(self):
        for bad in ("soon", "2026-12-28T00:00:00"):  # the second has no time zone
            with self.subTest(bad):
                self.refused("cannot be read", grant(1, expires=bad))
        self.refused("cannot be read", comment(1, g.grant_body(KEY, g.BATCH, "soon", EXPIRES)))

    def test_the_heading_and_the_marker_have_fixed_places(self):
        body = grant(1)["body"]
        self.accepted(comment(1, body.replace("\n", "\r\n") + "\r\n"))
        self.refused(g.NO_RECORD, comment(1, "Quoting:\n" + body))
        self.refused("cannot be read", comment(1, body + "\nand more"))

    def test_a_record_is_told_from_any_other_comment(self):
        for body in (grant(1)["body"], ended(1)["body"], grant(1)["body"].replace("\n", "\r\n")):
            self.assertTrue(g.is_record(body))
        for body in ("", None, "## Closed — F7 (R-0415)", "Quoting:\n" + grant(1)["body"], "## Merge grant notes"):
            self.assertFalse(g.is_record(body))


class GitHub:
    """Keeps each comment posted, by issue number. `down` fails every post."""

    def __init__(self):
        self.threads: dict[int, list[dict]] = {}
        self.down = False

    def __call__(self, args, **_kw):
        path = next(a for a in args if a.startswith("repos/"))
        if "POST" in args:
            if self.down:
                return subprocess.CompletedProcess(args, 1, "", "HTTP 502")
            number = int(path.split("/")[-2])
            body = Path(next(a for a in args if a.startswith("body=@"))[len("body=@"):]).read_text()
            count = sum(map(len, self.threads.values())) + 1
            self.threads.setdefault(number, []).append(comment(count, body))
            return subprocess.CompletedProcess(
                args, 0, f"https://github.com/{g.REPO}/issues/{number}#issuecomment-{count}\n", "")
        wanted = int(path.rsplit("/", 1)[1])
        body = next(c["body"] for rows in self.threads.values() for c in rows if c["id"] == wanted)
        return subprocess.CompletedProcess(args, 0, body + "\n", "")

    def count(self) -> int:
        return sum(map(len, self.threads.values()))


class SyncBase(unittest.TestCase):
    def setUp(self):
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        self.root = Path(folder.name)
        self.state = self.root / "batch-authorized.json"
        self.gh = GitHub()
        self.clock = NOW
        env = {k: v for k, v in os.environ.items() if k != "LANE"}
        for patcher in (mock.patch.dict(os.environ, {**env, "HOME": folder.name}, clear=True),
                        mock.patch.object(g, "STATE_DIR", self.root / "merge-grants"),
                        mock.patch.object(ba, "STATE_PATH", self.state),
                        mock.patch.object(ba, "_now", lambda: self.clock),
                        mock.patch.object(ba, "_ci_runner", lambda repo, deadline: self.read)):
            patcher.start()
            self.addCleanup(patcher.stop)
        self.pulls: list[dict] | None = []
        self.files = [["README.md", "modified"], ["docs/ide.md", "modified"]]

    def read(self, cmd):
        """The release PR's two reads."""
        answer = self.pulls if cmd[1] == "pr" else self.files
        return (1, "HTTP 500") if answer is None else (0, json.dumps(answer))

    def batch(self, *keys: str, **kw) -> None:
        ba.top_up(list(keys), ["gh pr merge", "gh pr merge"], rearm_used_up=True, **kw)

    def spend(self, key: str, *by: str) -> None:
        state = json.loads(self.state.read_text())
        for target, who in zip(state[key]["targets"], by):
            target.update(consumed=True, consumed_by=who)
        self.state.write_text(json.dumps(state))

    def release(self, version: str = "0.5", sha: str = HEAD, number: int = 77) -> None:
        rg.record_path().write_text(json.dumps({
            "version": version, "authorized_at": self.clock.isoformat(),
            "expires_at": (self.clock + timedelta(hours=12)).isoformat()}))
        self.pulls = [{"number": number, "state": "OPEN", "headRefName": f"release/{version}.0", "headRefOid": sha,
                       "baseRefName": "main", "isCrossRepository": False, "mergedAt": None}]

    def sync(self, only: str | None = None) -> list[str]:
        return g.sync(only, runner=self.gh)

    def covers(self, number: int, head: str = HEAD) -> str | None:
        return g.covers(self.gh.threads.get(number, []), f"F{number}", head, self.clock)


class BatchSyncTests(SyncBase):
    def test_a_new_grant_is_posted_once(self):
        self.batch("F7")
        self.assertIn("F7 batch: recorded until", self.sync()[0])
        self.assertIsNone(self.covers(7))
        self.assertEqual((self.sync(), self.gh.count()), ([], 1))

    def test_an_extended_grant_is_posted_again(self):
        self.batch("F7")
        self.sync()
        self.clock += timedelta(hours=6)
        self.batch("F7")
        self.sync()
        self.assertEqual(self.gh.count(), 2)
        self.clock += timedelta(hours=8)  # past the first record's end, not the second's
        self.assertIsNone(self.covers(7))
        self.assertEqual(self.sync(), [])

    def test_a_revoked_grant_gets_one_ended_record(self):
        self.batch("F7")
        self.sync()
        ba.revoke(["F7"])
        self.assertIn("F7 batch: ended", self.sync()[0])
        self.assertIn("batch grant ended at", self.covers(7))
        self.assertEqual((self.sync(), self.gh.count()), ([], 2))

    def test_a_grant_with_a_merge_left_is_not_ended(self):
        self.batch("F7")
        self.sync()
        self.spend("F7", "a-merge")
        self.assertEqual((self.sync(), self.gh.count()), ([], 1))
        self.spend("F7", "a-merge", "a-merge")
        self.assertIn("ended", self.sync()[0])

    def test_a_typed_line_reopens_a_used_up_grant_on_github_too(self):
        for spent in (("a-merge", "a-merge"), ("a-merge", "revoked-x")):
            with self.subTest(spent):
                self.batch("F7")
                self.sync()
                self.spend("F7", *spent)
                self.sync()
                self.assertIsNotNone(self.covers(7))
                self.clock += timedelta(minutes=1)
                self.batch("F7")
                self.sync()
                self.assertIsNone(self.covers(7))

    def test_an_expired_grant_needs_no_post(self):
        self.batch("F7")
        self.clock += timedelta(hours=13)
        self.assertEqual((self.sync(), self.gh.count()), ([], 0))

    def test_a_crash_after_the_post_costs_one_repeat_and_changes_nothing(self):
        self.batch("F7")
        with mock.patch.object(g.imc_waiver, "write_json_atomic", side_effect=OSError("disk")):
            self.assertIn(g.NOT_POSTED, self.sync()[0])
        self.assertIsNone(self.covers(7))
        self.sync()
        self.assertEqual(self.gh.count(), 2)
        self.assertIsNone(self.covers(7))
        self.assertEqual((self.sync(), self.gh.count()), ([], 2))

    def test_a_failed_post_does_not_stop_the_next_key_and_is_tried_again(self):
        self.batch("F7", "F8")
        real = g.imc_waiver.post_and_confirm

        def fails_for_seven(repo, number, body, runner):
            if number == 7:
                raise SystemExit("HTTP 502")
            return real(repo, number, body, runner)

        with mock.patch.object(g.imc_waiver, "post_and_confirm", fails_for_seven):
            lines = self.sync()
        self.assertEqual([g.NOT_POSTED in line for line in lines], [True, False])
        self.assertEqual(set(self.gh.threads), {8})
        self.sync()
        self.assertEqual(set(self.gh.threads), {7, 8})

    def test_an_unreadable_entry_does_not_stop_the_next_key(self):
        self.batch("F7", "F8")
        state = json.loads(self.state.read_text())
        del state["F7"]["authorized_at"]
        self.state.write_text(json.dumps(state))
        self.assertIn(g.NOT_POSTED, self.sync()[0])
        self.assertEqual(set(self.gh.threads), {8})

    def test_only_this_repos_keys_are_posted(self):
        self.batch("H7", "F8")
        self.sync()
        self.assertEqual(set(self.gh.threads), {8})

    def test_one_key_alone(self):
        self.batch("F7", "F8")
        self.sync("f8")
        self.assertEqual(set(self.gh.threads), {8})

    def test_lanes_two_and_three_are_refused(self):
        self.batch("F7")
        for lane in ("2", "3"):
            with self.subTest(lane), mock.patch.dict(os.environ, {"LANE": lane}), self.assertRaises(SystemExit):
                self.sync()
        self.assertEqual(self.gh.count(), 0)
        with mock.patch.dict(os.environ, {"LANE": "1"}):
            self.assertEqual(len(self.sync()), 1)

    def test_a_test_run_never_reaches_the_real_folder(self):
        self.batch("F7")
        with mock.patch.object(g, "STATE_DIR", g.REAL_STATE_DIR):
            self.assertEqual((self.sync(), g.is_posted("F7")), ([], None))
        self.assertEqual(self.gh.count(), 0)

    def test_the_grant_files_are_never_written(self):
        self.batch("F7")
        self.release()
        before = {p: p.read_bytes() for p in (self.state, rg.record_path())}
        self.sync()
        self.assertEqual({p: p.read_bytes() for p in before}, before)


class ReleaseSyncTests(SyncBase):
    def test_the_release_pr_gets_a_record_for_the_head_it_was_checked_at(self):
        self.release()
        self.assertIn(f"F77 release-0.5: recorded for head {HEAD[:12]}", self.sync()[0])
        self.assertIsNone(self.covers(77))
        self.assertIn("is for head", self.covers(77, OTHER))
        self.assertEqual((self.sync(), self.gh.count()), ([], 1))
        self.pulls[0]["headRefOid"] = OTHER
        self.sync()
        self.assertIsNone(self.covers(77, OTHER))

    def test_a_release_pr_that_changes_another_file_gets_no_record(self):
        self.release()
        self.files.append(["tools/x.py", "modified"])
        self.assertEqual((self.sync(), self.gh.count()), ([], 0))

    def test_a_pr_that_is_not_open_gets_no_record(self):
        for change in ({"state": "CLOSED"}, {"state": "MERGED", "mergedAt": STAMP}, {"isCrossRepository": True}):
            with self.subTest(change):
                self.release()
                self.pulls[0].update(change)
                self.assertEqual((self.sync(), self.gh.count()), ([], 0))

    def test_an_approval_past_its_time_gets_no_record(self):
        self.release()
        self.clock += timedelta(hours=13)
        self.assertEqual((self.sync(), self.gh.count()), ([], 0))

    def test_a_failed_read_is_said(self):
        self.release()
        self.files = None
        self.assertIn(g.NOT_POSTED, self.sync()[0])
        self.pulls = None
        self.assertIn(g.NOT_POSTED, self.sync()[0])

    def test_a_batch_grant_on_the_same_pr_is_kept_apart(self):
        self.release()
        self.batch("F77")
        self.sync()
        self.assertEqual((self.sync(), self.gh.count()), ([], 2))
        ba.revoke(["F77"])
        self.sync()
        self.assertIsNone(self.covers(77))
        self.assertIsNotNone(self.covers(77, OTHER))

    def test_another_versions_approval_ends_the_earlier_one(self):
        self.release()
        self.batch("F77")
        self.sync()
        self.release("0.6", OTHER, 78)
        self.assertEqual(len(self.sync()), 2)
        self.assertIsNone(self.covers(78, OTHER))
        self.assertIn("release-0.5 grant ended", g.covers(
            [c for c in self.gh.threads[77] if "by=release" in c["body"]], "F77", HEAD, self.clock))
        self.assertIsNone(self.covers(77))  # its BATCH grant still stands
        self.assertEqual(self.sync(), [])

    def test_an_earlier_version_past_its_time_needs_no_ended_record(self):
        self.release()
        self.sync()
        self.clock += timedelta(hours=13)
        self.release("0.6", OTHER, 78)
        self.assertEqual(len(self.sync()), 1)


class ReportTests(SyncBase):
    def test_status_says_what_is_posted_and_posts_nothing(self):
        self.assertEqual(g.status(), ["merge-grant: no live merge grant"])
        self.batch("F7", "F8")
        self.release()
        self.sync("F7")
        text = "\n".join(g.status())
        self.assertRegex(text, r"F7 batch: live until .*, posted")
        self.assertRegex(text, r"F8 batch: live until .*, not posted")
        self.assertRegex(text, r"release-0.5: live until .*, not posted")
        self.assertEqual(self.gh.count(), 1)
        self.sync()
        self.assertRegex("\n".join(g.status()), rf"release-0.5: live until .*, posted on F77 for head {HEAD[:12]}")

    def test_is_posted_follows_the_grant(self):
        self.assertIsNone(g.is_posted("F7"))
        self.batch("F7")
        self.assertIs(g.is_posted("f7"), False)
        self.sync()
        self.assertIs(g.is_posted("F7"), True)
        ba.revoke(["F7"])
        self.assertIsNone(g.is_posted("F7"))

    def test_is_posted_asks_about_the_release_pr_by_its_own_number(self):
        self.release()
        self.assertIsNone(g.is_posted("F1523"))
        self.assertIs(g.is_posted("F1523", "77"), False)
        self.sync()
        self.assertIs(g.is_posted("F1523", "77"), True)
        self.pulls[0]["headRefOid"] = OTHER
        self.assertIs(g.is_posted("F1523", "77"), False)
        self.assertIsNone(g.is_posted("F1523", "78"))

    def test_the_command_exits_one_when_a_record_was_not_posted(self):
        self.batch("F7")
        with mock.patch.object(g, "_gh", self.gh), contextlib.redirect_stdout(io.StringIO()) as out:
            self.gh.down = True
            self.assertEqual(g.main(["sync"]), 1)
            self.gh.down = False
            self.assertEqual((g.main(["sync", "--key", "F7"]), g.main(["sync"]), g.main(["status"])), (0, 0, 0))
        self.assertEqual(len(out.getvalue().splitlines()), 3)


if __name__ == "__main__":
    unittest.main()
