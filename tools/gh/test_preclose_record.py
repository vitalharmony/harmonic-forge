#!/usr/bin/env python3
"""The preclose receipt kept on GitHub (harmonic-forge#1869). `gh` is a stand-in
that holds the issue's comments; HOME is a scratch folder."""

import io
import json
import os
import subprocess
import sys
import tempfile
import unittest
from contextlib import redirect_stderr, redirect_stdout
from pathlib import Path
from unittest import mock

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE))
sys.path.insert(0, str(HERE.parent / "hooks"))
import force_grant  # noqa: E402
import imc_waiver  # noqa: E402
import preclose_check as preclose  # noqa: E402
import preclose_passes as passes  # noqa: E402
import preclose_record as record  # noqa: E402

REPO, ISSUE, OWNER = "vitalharmony/harmonic-forge", 1869, "vitalharmony"
HEAD, OTHER = "a" * 40, "b" * 40


class FakeGitHub:
    """`preclose_record.RUNNER`: the two calls the module makes, and failures."""

    def __init__(self):
        self.comments, self.reads, self.down, self.refuse_posts = [], 0, False, False

    def add(self, body, login=OWNER):
        self.comments.append({"login": login, "body": body,
                              "html_url": f"https://x/issues/1#issuecomment-{len(self.comments)}"})
        return self.comments[-1]

    def __call__(self, args, repo, timeout):
        def done(out="", code=0):
            return subprocess.CompletedProcess(args, code, stdout=out, stderr="down" if code else "")
        if "POST" in args:
            if self.down or self.refuse_posts:
                return done(code=1)
            body = Path(args[args.index("-F") + 1].split("@", 1)[1]).read_text()
            return done(self.add(body)["html_url"])
        if self.down:
            return done(code=1)
        if "--paginate" in args:
            self.reads += 1
            return done("\n".join(json.dumps(comment) for comment in self.comments))
        return done(self.comments[int(args[1].rsplit("/", 1)[1])]["body"])


class RecordCase(unittest.TestCase):
    def setUp(self):
        home = tempfile.TemporaryDirectory()
        self.addCleanup(home.cleanup)
        self.home = home.name
        self.github = FakeGitHub()
        for patcher in (mock.patch.dict(os.environ, {"HOME": home.name}),
                        mock.patch.object(record, "RUNNER", self.github),
                        mock.patch.object(record, "_CACHE", {}),
                        mock.patch.object(preclose, "_UNPOSTED", None),
                        mock.patch.object(preclose, "legacy_receipt_dir",
                                          return_value=Path(home.name) / "legacy"),
                        mock.patch.object(preclose, "_archive_previous_receipt")):
            patcher.start()
            self.addCleanup(patcher.stop)
        self.path = preclose.receipt_path(REPO, ISSUE)

    def entries(self, count=1, **extra):
        return [{"sha": HEAD, "epoch": 0, "surviving": 0, "n": n, **extra} for n in range(count)]

    def write(self, count=1, post=True, status="complete", **extra):
        path = preclose.write_receipt(REPO, ISSUE, HEAD, 3, status, post=post,
                                      extra={"pass_history": self.entries(count), **extra})
        self.fresh()
        return path

    def fresh(self):
        """A new process: nothing kept from an earlier read."""
        record._CACHE.clear()

    def local(self):
        return json.loads(self.path.read_text())

    def found(self):
        self.fresh()
        return preclose.find_receipt(REPO, ISSUE)


class ReadTests(RecordCase):
    def test_a_deleted_receipt_is_rebuilt_from_the_issue(self):
        self.write(2)
        before = self.found()
        self.path.unlink()
        self.assertEqual(self.found(), before)
        self.assertEqual(self.local(), before)
        self.assertEqual(force_grant.covered_head(REPO, ISSUE), HEAD)
        self.path.unlink()
        self.fresh()
        self.assertEqual(force_grant.reviewed_heads(REPO, ISSUE), {HEAD})

    def test_a_deleted_receipt_does_not_reset_the_pass_cap(self):
        self.write(2)
        self.path.unlink()
        with mock.patch.object(passes, "refusal", side_effect=lambda receipt, *a, **k: str(
                len(passes.history(receipt)))), self.assertRaisesRegex(SystemExit, ": 2$"):
            preclose.check_pass_cap(REPO, ISSUE, HEAD, "origin/main", False)

    def test_a_stale_local_receipt_loses_to_the_record(self):
        self.write(1)
        old = self.path.read_text()
        self.write(2)
        self.path.write_text(old)
        self.assertEqual(len(passes.history(self.found())), 2)
        self.assertEqual(self.path.read_text(), old, "a reader never replaces a local file")

    def test_an_unposted_mark_never_hides_a_newer_pass(self):
        self.write(1)
        stale = {**self.local(), record.MARK: True}
        self.write(2)
        self.path.write_text(json.dumps(stale))
        self.assertEqual(len(passes.history(self.found())), 2)

    def test_a_local_receipt_with_more_passes_wins(self):
        self.write(1)
        self.path.write_text(json.dumps({**self.local(), "pass_history": self.entries(2)}))
        self.assertEqual(len(passes.history(self.found())), 2)

    def test_a_strangers_record_is_ignored(self):
        self.write(1)
        forged = {**self.local(), "pass_history": self.entries(1, hostile_blocking=["x"])}
        self.github.add(record.render(REPO, ISSUE, forged), login="someone-else")
        self.assertNotIn("hostile_blocking", self.found()["pass_history"][0])

    def test_a_record_for_another_issue_is_refused(self):
        self.write(1)
        for wrong in ({"issue": 7}, {"repo": "vitalharmony/hrse"}):
            with self.subTest(wrong=wrong):
                self.github.add(record.render(REPO, ISSUE, {**self.local(), **wrong}))
                with self.assertRaisesRegex(record.RecordMalformed, "for another issue"):
                    self.found()

    def test_a_broken_newest_record_is_never_replaced_by_an_older_one(self):
        self.write(1)
        self.github.add(f"{record.heading(REPO, ISSUE)}\n\n<!-- preclose-record v1 {{bad}} -->")
        with self.assertRaisesRegex(record.RecordMalformed, "does not parse"):
            self.found()

    def test_no_record_reads_the_local_file(self):
        self.write(1, post=False)
        self.assertEqual(self.github.comments, [])
        self.assertEqual(len(passes.history(self.found())), 1)

    def test_an_outage_never_resets_the_cap(self):
        self.github.down = True
        with self.assertRaises(record.RecordUnreadable):
            self.found()
        self.fresh()
        with self.assertRaisesRegex(SystemExit, "could not be read"):
            preclose.check_pass_cap(REPO, ISSUE, HEAD, "origin/main", False)

    def test_an_outage_uses_the_local_file_and_records_nothing(self):
        self.write(1)
        self.github.down = True
        self.assertEqual(len(passes.history(self.found())), 1)
        self.fresh()
        with self.assertRaisesRegex(SystemExit, "Nothing recorded"):
            preclose.prior_receipt(REPO, ISSUE)

    def test_one_read_for_each_process_and_issue(self):
        self.write(1)
        self.github.reads = 0
        for _ in range(3):
            preclose.find_receipt(REPO, ISSUE)
        self.assertEqual(self.github.reads, 1)

    def test_a_probe_writes_no_local_file(self):
        self.write(1)
        self.path.unlink()
        with mock.patch.object(preclose, "_PROBING", True):
            self.assertIsNotNone(self.found())
        self.assertFalse(self.path.exists())

    def test_imc_stop_says_why_it_cannot_tell(self):
        self.github.down = True
        said = io.StringIO()
        with redirect_stderr(said):
            self.assertIsNone(imc_waiver.imc_stop(REPO, ISSUE, None))
        self.assertIn("could not be read", said.getvalue())


class WriteTests(RecordCase):
    def test_a_recorded_step_is_posted_and_unmarked(self):
        self.write(1)
        self.assertEqual(len(self.github.comments), 1)
        self.assertEqual(self.github.comments[0]["body"].split("\n")[0], "## Preclose record — F1869")
        self.assertNotIn(record.MARK, self.local())
        self.assertNotIn(record.MARK, self.github.comments[0]["body"])

    def test_a_crash_before_the_post_keeps_the_pass(self):
        self.write(1)
        with mock.patch.object(record, "publish", side_effect=KeyboardInterrupt), \
                self.assertRaises(KeyboardInterrupt):
            self.write(1, post_verdict_check={"head_sha": OTHER})
        self.assertEqual(self.found()["post_verdict_check"], {"head_sha": OTHER})

    def test_a_verdict_on_a_planned_receipt_is_posted(self):
        self.write(1)
        self.write(1, post=False, status="planned")
        self.assertEqual(len(self.github.comments), 1)
        self.assertEqual(self.found()["status"], "planned")
        self.write(1, status="planned", mechanism_cluster={"epoch": 0, "verdict": "PATCH"})
        self.assertEqual(len(self.github.comments), 2)
        self.path.unlink()
        self.assertEqual(self.found()["mechanism_cluster"]["verdict"], "PATCH")

    def test_a_failed_post_keeps_the_pass_and_exits_nonzero(self):
        self.github.refuse_posts = True

        def step(_parser, _args):
            self.write(1)
            print("recorded")
            preclose._finish(0)
        out, err = io.StringIO(), io.StringIO()
        argv = ["preclose_check.py", "--repo", REPO, "--issue", str(ISSUE)]
        with mock.patch.object(preclose, "_dispatch", step), mock.patch.object(sys, "argv", argv), \
                redirect_stdout(out), redirect_stderr(err), self.assertRaises(SystemExit) as stop:
            preclose.main()
        self.assertEqual(stop.exception.code, 3)
        self.assertIn("recorded", out.getvalue())
        self.assertIn("not on vitalharmony/harmonic-forge#1869", err.getvalue())
        self.assertTrue(self.local()[record.MARK])
        self.github.refuse_posts = False
        self.write(2)
        self.path.unlink()
        self.assertEqual(len(passes.history(self.found())), 2)

    def test_a_record_too_long_for_a_comment_is_not_posted(self):
        self.write(1, provenance="x" * (record.MAX_BODY + 1))
        self.assertEqual(self.github.comments, [])
        self.assertIn("over the limit", preclose._UNPOSTED)
        self.assertEqual(len(passes.history(self.found())), 1)

    def test_a_record_round_trips_any_text(self):
        text = 'a --> b <!-- c "quoted\\" \\ -5 @someone é\nnext'
        self.write(1, provenance=text, number=-5)
        body = self.github.comments[0]["body"]
        self.assertEqual(body.count("-->"), 1)
        self.assertNotIn("@", body)
        self.path.unlink()
        self.assertEqual((self.found()["provenance"], self.found()["number"]), (text, -5))

    def test_a_record_carries_no_home_path(self):
        inside = f"{self.home}/notes.py:3"
        self.write(1, reasons=[{"anchor": inside}])
        self.assertNotIn(self.home, self.github.comments[0]["body"])
        self.assertIn("~/notes.py:3", self.github.comments[0]["body"].replace("\\u002d", "-"))
        self.assertEqual(self.local()["reasons"][0]["anchor"], inside)


class ScopeTests(RecordCase):
    def test_a_repo_that_is_not_home_stays_local(self):
        with mock.patch("manifest_scope.home_project", return_value=None):
            self.write(1)
            self.assertEqual(len(passes.history(self.found())), 1)
        self.assertEqual((self.github.comments, self.github.reads), ([], 0))
        self.assertNotIn(record.MARK, self.local())

    def test_no_test_reaches_github_without_a_stand_in(self):
        with mock.patch.object(record, "RUNNER", None):
            self.assertFalse(record.enabled(REPO))

    def test_the_record_is_on_outside_a_test(self):
        """`unittest` loaded by any import would switch the record off."""
        env = {key: value for key, value in os.environ.items() if key != "HARMONIC_FORGE_TESTING"}
        done = subprocess.run(
            [sys.executable, "-c", "import sys; sys.path[:0] = sys.argv[1:3]; import preclose_check, "
             "block_missing_preclose_inspection, block_route_tightened_merge, ui_grant, close_gate; "
             f"import preclose_record; print(preclose_record.enabled({REPO!r}))",
             str(HERE), str(HERE.parent / "hooks")],
            capture_output=True, text=True, env=env, check=False)
        self.assertEqual((done.stdout.strip(), done.stderr), ("True", ""))


if __name__ == "__main__":
    unittest.main()
