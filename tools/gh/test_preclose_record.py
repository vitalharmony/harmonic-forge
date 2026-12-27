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
import test_preclose_check as steps  # noqa: E402

REPO, ISSUE, OWNER = "vitalharmony/harmonic-forge", 1869, "vitalharmony"
HEAD, OTHER = "a" * 40, "b" * 40


class FakeGitHub:
    """`preclose_record.RUNNER`: the two calls the module makes, and failures."""

    def __init__(self):
        self.comments, self.reads, self.posts = [], 0, 0
        self.down = self.refuse_posts = self.deny_landed = False
        self.login = OWNER

    def add(self, body, login=OWNER):
        self.comments.append({"login": login, "body": body,
                              "html_url": f"https://x/issues/1#issuecomment-{len(self.comments)}"})
        return self.comments[-1]

    def __call__(self, args, repo, timeout):
        def done(out="", code=0):
            return subprocess.CompletedProcess(args, code, stdout=out, stderr="down" if code else "")
        if "POST" in args:
            self.posts += 1
            if self.down or self.refuse_posts:
                return done(code=1)
            body = Path(args[args.index("-F") + 1].split("@", 1)[1]).read_text()
            url = self.add(body, self.login)["html_url"]
            return done(code=1) if self.deny_landed else done(url)
        if self.down:
            return done(code=1)
        if "--paginate" in args:
            self.reads += 1
            return done("\n".join(json.dumps(comment, ensure_ascii=False) for comment in self.comments))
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
                        mock.patch.object(preclose, "legacy_receipt_dir",
                                          return_value=Path(home.name) / "legacy"),
                        mock.patch.object(preclose, "_archive_previous_receipt")):
            patcher.start()
            self.addCleanup(patcher.stop)
        self.path = preclose.receipt_path(REPO, ISSUE)

    def entries(self, count=1, **extra):
        return [{"sha": HEAD, "epoch": 0, "surviving": 0, "n": n, **extra} for n in range(count)]

    def write(self, count=1, status="complete", **extra):
        path = preclose.write_receipt(REPO, ISSUE, HEAD, 3, status,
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

    def test_the_record_wins_over_any_local_file(self):
        self.write(1)
        self.path.write_text(json.dumps({**self.local(), "pass_history": self.entries(2)}))
        self.assertEqual(len(passes.history(self.found())), 1)
        self.path.write_text("not json")
        self.assertEqual(len(passes.history(self.found())), 1)
        self.fresh()
        self.assertEqual(force_grant.reviewed_heads(REPO, ISSUE), {HEAD})

    def test_no_record_reads_the_local_file(self):
        self.write(2)
        self.github.comments.clear()
        self.assertEqual(len(passes.history(self.found())), 2)

    def test_an_ordinary_comment_after_the_record_is_skipped(self):
        self.write(1)
        self.github.add("Merged.\n\n" + record.heading(REPO, ISSUE))
        self.assertEqual(len(passes.history(self.found())), 1)

    def test_a_comment_with_a_line_separator_is_read(self):
        self.write(1)
        self.github.add("one\u2028two\u2029three\x85four")
        self.assertEqual(len(passes.history(self.found())), 1)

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

    def test_an_outage_never_resets_the_cap(self):
        self.github.down = True
        with self.assertRaises(record.RecordUnreadable):
            self.found()
        self.fresh()
        with self.assertRaisesRegex(SystemExit, "could not be read"):
            preclose.check_pass_cap(REPO, ISSUE, HEAD, "origin/main", False)

    def test_an_outage_refuses_with_a_local_file_too(self):
        self.write(1)
        self.github.down = True
        with self.assertRaisesRegex(record.RecordUnreadable, "could not be read"):
            self.found()
        with self.assertRaises(record.RecordUnreadable):
            force_grant.reviewed_heads(REPO, ISSUE)
        with self.assertRaisesRegex(SystemExit, "Nothing recorded"):
            preclose.prior_receipt(REPO, ISSUE)

    def test_a_cached_file_never_replaces_one(self):
        self.path.parent.mkdir(parents=True)
        self.path.write_text("mine")
        preclose._cache_record(self.path, {"theirs": 1})
        self.assertEqual(self.path.read_text(), "mine")
        self.assertEqual(list(self.path.parent.iterdir()), [self.path])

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
    def test_a_recorded_step_is_on_the_issue_and_here(self):
        self.write(1)
        self.assertEqual(self.github.posts, 1)
        self.assertEqual(self.github.comments[0]["body"].split("\n")[0], "## Preclose record — F1869")
        self.assertEqual(self.found(), self.local())

    def test_a_post_that_never_lands_records_nothing(self):
        self.write(1)
        before = self.path.read_text()
        self.github.refuse_posts = True
        with self.assertRaisesRegex(SystemExit, "not recorded on vitalharmony/harmonic-forge#1869.*Run the step again"):
            self.write(2)
        self.assertEqual(self.github.posts, 1 + record.TRIES)
        self.assertEqual(self.path.read_text(), before)
        self.assertEqual(len(passes.history(self.found())), 1)

    def test_a_post_that_landed_is_not_posted_twice(self):
        self.github.deny_landed = True
        self.write(1)
        self.assertEqual((self.github.posts, len(self.github.comments)), (1, 1))
        self.assertEqual(len(passes.history(self.local())), 1)

    def test_an_unreadable_issue_stops_the_posting(self):
        def lost(*_args, **_kwargs):
            raise record.RecordUnreadable("the read is down.")
        with mock.patch.object(record, "latest", lost), \
                self.assertRaisesRegex(SystemExit, "not known whether.*the read is down.*Open the issue.*posted "
                                                   "while this step ran.*unless it is a plan") as said:
            self.write(1)
        self.assertNotRegex(str(said.exception), "not recorded|Run the step again")
        self.assertEqual(self.github.posts, 1)
        self.assertFalse(self.path.exists())

    def test_a_post_that_the_issue_does_not_show_is_not_recorded(self):
        """The post and its read-back succeed, but the comment is not the home account's."""
        self.github.login = "someone-else"
        with self.assertRaisesRegex(SystemExit, "does not show it"):
            self.write(1)
        self.assertEqual((self.github.posts, self.path.exists()), (record.TRIES, False))

    def test_a_record_too_long_for_a_comment_is_refused_before_the_post(self):
        with self.assertRaisesRegex(SystemExit, "over the limit"):
            self.write(1, provenance="x" * (record.MAX_BODY + 1))
        self.assertEqual((self.github.posts, self.path.exists()), (0, False))

    def test_a_failed_local_write_says_the_step_is_recorded(self):
        for name in ("_replace_json", "_archive_previous_receipt"):
            with self.subTest(name=name), \
                    mock.patch.object(preclose, name, side_effect=OSError("disk full")), \
                    self.assertRaisesRegex(SystemExit, "IS recorded.*Do not run it again.*a plan: run that again.*disk full"):
                self.write(1)
        self.path.parent.mkdir(parents=True, exist_ok=True)
        self.path.parent.rmdir()
        self.path.parent.write_text("a file where the folder goes")
        with self.assertRaisesRegex(SystemExit, "IS recorded.*Do not run it again"):
            self.write(1)
        self.assertEqual(len(passes.history(self.found())), 1)
        with mock.patch.object(preclose, "_replace_json", side_effect=OSError("disk full")), \
                mock.patch.object(record, "enabled", return_value=False), self.assertRaises(OSError):
            self.write(1)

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

    def test_a_manifest_that_does_not_load_is_not_a_no(self):
        broken = Path(self.home) / "projects.toml"
        broken.write_text("[[project]\n")
        with mock.patch.dict(os.environ, {"FORGE_PROJECTS_MANIFEST": str(broken)}), \
                self.assertRaisesRegex(record.RecordUnreadable, "projects.toml does not load"):
            self.found()

    def test_the_test_switch_works_only_away_from_the_real_home(self):
        real = mock.Mock(pw_dir=self.home)
        with mock.patch.object(record, "RUNNER", None), \
                mock.patch.dict(os.environ, {"HARMONIC_FORGE_TESTING": "1"}):
            self.assertFalse(record.enabled(REPO))
            for home in (self.home, f"{self.home}/x/.."):
                with mock.patch.object(record.pwd, "getpwuid", return_value=real), \
                        mock.patch.dict(os.environ, {"HOME": home}):
                    self.assertTrue(record.enabled(REPO))
                    with self.assertRaisesRegex(record.RecordUnreadable, "may not reach GitHub"):
                        self.found()
            with mock.patch.object(record.pwd, "getpwuid", side_effect=KeyError):
                self.assertTrue(record.enabled(REPO))

    def test_the_real_runner_is_the_hooks_own(self):
        import close_gate
        import hook_identity
        with mock.patch.object(record, "RUNNER", None), mock.patch.object(record, "_testing", return_value=False), \
                mock.patch.object(close_gate.STATE, "gh_bin", "/real/gh"), \
                mock.patch.object(hook_identity, "run_gh") as run_gh:
            record._runner(REPO, 5)(["gh", "api", "x"], capture_output=True)
        run_gh.assert_called_once_with(("api", "x"), repo=REPO, timeout=5, gh_bin="/real/gh")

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


class StepTests(steps.ScratchRepo):
    """Each step finds the receipt on the issue: the local file is deleted before it."""

    HRSE, N = "vitalharmony/hrse", 1208

    def setUp(self):
        super().setUp()
        self.github = FakeGitHub()
        for patcher in (mock.patch.object(record, "RUNNER", self.github),
                        mock.patch.object(record, "_CACHE", {})):
            patcher.start()
            self.addCleanup(patcher.stop)

    def lose(self):
        steps.preclose.receipt_path(self.HRSE, self.N).unlink(missing_ok=True)
        record._CACHE.clear()

    def test_plan_complete_and_the_pass_cap_read_the_record(self):
        for number in (1, 2):
            self.commit(f"scripts/change{number}.py")
            self.lose()
            self.assertIn("refuters:", self.plan(tier="fast"))
            self.assertEqual(len(self.github.comments), 2 * number - 1, "a plan is posted")
            self.lose()
            self.assertIn(f"recorded pass {number} of", self.complete())
        self.commit("scripts/change3.py")
        self.lose()
        with self.assertRaisesRegex(SystemExit, "pass"):
            self.plan(tier="fast")

    def test_a_plan_carries_the_records_passes_not_the_local_files(self):
        self.commit("scripts/change1.py")
        self.plan(tier="fast")
        self.complete()
        self.commit("scripts/change2.py")
        path = steps.preclose.receipt_path(self.HRSE, self.N)
        path.write_text(json.dumps({**json.loads(path.read_text()), "pass_history": []}))
        record._CACHE.clear()
        self.plan(tier="fast")
        record._CACHE.clear()
        self.assertEqual(len(record.latest(self.HRSE, self.N)["pass_history"]), 1)

    def test_a_completion_reads_the_plan_from_the_record(self):
        self.commit("scripts/change.py")
        old = self.findings_file([])
        os.utime(old, (1, 1))
        self.plan(tier="fast")
        self.lose()
        with self.assertRaisesRegex(SystemExit, "a previous pass's findings"):
            self.complete(findings_path=old)

    def test_a_plan_whose_local_write_failed_is_run_again(self):
        self.commit("scripts/change.py")
        with mock.patch.object(steps.preclose, "_replace_json", side_effect=OSError("disk full")), \
                self.assertRaisesRegex(SystemExit, "a plan: run that again"):
            self.plan(tier="fast")
        planned = record.latest(self.HRSE, self.N)["planned_at"]
        self.assertIn("refuters:", self.plan(tier="fast"))
        self.assertEqual(record.latest(self.HRSE, self.N)["planned_at"], planned)

    def test_a_plan_that_is_not_recorded_prints_no_panel(self):
        self.commit("scripts/change.py")
        self.github.refuse_posts = True
        said = io.StringIO()
        with redirect_stdout(said), mock.patch.object(steps.contextlib, "redirect_stdout",
                                                      lambda _buffer: steps.contextlib.nullcontext()), \
                self.assertRaisesRegex(SystemExit, "not recorded"):
            self.plan(tier="fast")
        self.assertEqual(said.getvalue(), "")

    def test_every_other_step_reads_the_record(self):
        """Stopped at its first look at the receipt: none may see fewer passes."""
        class Seen(Exception):
            pass

        def look(receipt, *_args, **_kwargs):
            raise Seen(len((receipt or {}).get("pass_history") or []))
        tool, head = steps.preclose, "a" * 40
        entries = [{"sha": head, "epoch": 0, "surviving": 0, "n": n} for n in range(2)]
        args = steps._Args(repo=self.HRSE, issue=self.N, base="base", head="HEAD", main="base", findings=None,
                           envelope="e", force=False, threat_model="good-faith", comment_url="u",
                           cluster_verdict="PATCH")
        calls = {
            "--post-verdict": ("history", lambda: tool.post_verdict(args)),
            "--rebase-verdict": ("rebase_reviewed_entry", lambda: tool.rebase_verdict(args)),
            "--cluster-verdict": ("history", lambda: tool.cluster_verdict(args)),
            "the forced cap": ("refusal", lambda: tool.check_pass_cap(self.HRSE, self.N, head, "base", True)),
            "the force probe": ("force_head", lambda: tool.require_force_grant(self.HRSE, self.N, head)),
        }
        for step, (reader, call) in calls.items():
            with self.subTest(step=step):
                tool.write_receipt(self.HRSE, self.N, head, 3, "complete", extra={"pass_history": entries})
                self.lose()
                with mock.patch.object(tool, "_PROBING", step == "the force probe"), \
                        mock.patch.object(tool, "load_findings", return_value=[]), \
                        mock.patch.object(tool, "_require_repo_and_head", return_value=head), \
                        mock.patch.object(tool, "_require_branch_head"), \
                        mock.patch.object(tool.preclose_passes, "ancestry_refusal", return_value=None), \
                        mock.patch.object(tool.preclose_passes, reader, look), \
                        self.assertRaisesRegex(Seen, "^2$"):
                    call()


if __name__ == "__main__":
    unittest.main()
