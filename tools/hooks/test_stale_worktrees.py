"""harmonic-forge#1362: tests for the post-merge stale-worktree warning.

Temporary git repos stand in for lane worktrees; a fake runner answers every
`gh` call and passes `git` through. Nothing reads the real root or the network."""
from __future__ import annotations

import io
import json
import re
import shlex
import subprocess
import sys
import tempfile
import time
import unittest
from contextlib import redirect_stderr, redirect_stdout
from pathlib import Path
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parent))
import batch_consume
import stale_worktrees as sw

REPO = "vitalharmony/hrse"


def git(path: Path, *args: str) -> str:
    return subprocess.run(["git", "-C", str(path), *args], capture_output=True, text=True,
                          check=True).stdout.strip()


class FakeRunner:
    """Answers `gh` calls from a table; runs `git` for real."""

    def __init__(self, main_sha: str, pulls: dict[str, tuple[int, str]] | None = None,
                 merged: bool = True):
        self.main_sha = main_sha
        self.pulls = pulls or {}
        self.merged = merged
        self.gh_calls: list[list[str]] = []
        self.timeouts: list[float] = []

    def __call__(self, cmd, **kwargs):
        if cmd[0] != "gh":
            return subprocess.run(cmd, **kwargs)
        self.gh_calls.append(cmd)
        self.timeouts.append(kwargs.get("timeout"))
        path = cmd[2]
        if path.endswith("/branches/main"):
            return subprocess.CompletedProcess(cmd, 0, self.main_sha + "\n", "")
        if "/pulls/" in path:
            return subprocess.CompletedProcess(cmd, 0, "true\n" if self.merged else "false\n", "")
        head = path.split("/commits/")[1].split("/")[0]
        code, body = self.pulls.get(head, (0, "[]"))
        if code == 422:
            return subprocess.CompletedProcess(cmd, 1, "", "gh: No commit found (HTTP 422)")
        return subprocess.CompletedProcess(cmd, code, body, "")


class Fixture(unittest.TestCase):
    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp())
        self.origin = self.tmp / "origin"
        self.origin.mkdir()
        git(self.origin, "init", "-q", "-b", "main")
        git(self.origin, "-c", "user.email=t@t", "-c", "user.name=t", "commit", "-q",
            "--allow-empty", "-m", "base")
        self.base = git(self.origin, "rev-parse", "HEAD")
        self.root = self.tmp / "worktrees"
        self.root.mkdir()

    def clone(self, name: str, url: str = f"https://github.com/{REPO}.git") -> Path:
        path = self.root / name
        subprocess.run(["git", "clone", "-q", str(self.origin), str(path)], check=True)
        git(path, "remote", "set-url", "origin", url)
        return path

    def advance_main(self) -> str:
        git(self.origin, "-c", "user.email=t@t", "-c", "user.name=t", "commit", "-q",
            "--allow-empty", "-m", "merged")
        return git(self.origin, "rev-parse", "HEAD")

    def deadline(self, seconds: float = 15.0) -> float:
        return time.monotonic() + seconds


class StaleScan(Fixture):
    def test_1_a_behind_worktree_with_no_pr_is_named(self):
        self.clone("hrse2-1-impl")
        new = self.advance_main()
        path = self.root / "hrse2-1-impl"
        found, timed_out, errors = sw.stale_worktrees(REPO, new, self.root, self.deadline(), FakeRunner(new))
        self.assertEqual([f["dir"] for f in found], ["hrse2-1-impl"])
        self.assertEqual(found[0]["label"], "no PR")
        # AC1 names each worktree by directory, branch and short HEAD (pass 2, survivor 2).
        self.assertEqual(found[0]["branch"], git(path, "rev-parse", "--abbrev-ref", "HEAD"))
        self.assertEqual(found[0]["head"], git(path, "rev-parse", "HEAD")[:9])
        self.assertNotEqual(found[0]["head"], new[:9])
        self.assertEqual((timed_out, errors), (0, 0))

    def test_1b_a_fetched_head_that_is_not_an_ancestor_is_behind(self):
        """AC2's second clause: the new head's object is present (fetched) but HEAD
        is a diverged local commit, so the cat-file check alone cannot decide."""
        path = self.clone("hrse2-1b-impl")
        git(path, "-c", "user.email=t@t", "-c", "user.name=t", "commit", "-q",
            "--allow-empty", "-m", "local work")
        new = self.advance_main()
        git(path, "remote", "set-url", "origin", str(self.origin))
        git(path, "fetch", "-q", "origin")
        git(path, "remote", "set-url", "origin", f"https://github.com/{REPO}.git")
        git(path, "cat-file", "-e", f"{new}^{{commit}}")  # present, so the ancestor path decides
        found, _, _ = sw.stale_worktrees(REPO, new, self.root, self.deadline(), FakeRunner(new))
        self.assertEqual([f["dir"] for f in found], ["hrse2-1b-impl"])
        self.assertEqual(found[0]["head"], git(path, "rev-parse", "HEAD")[:9])
        self.assertEqual(found[0]["branch"], git(path, "rev-parse", "--abbrev-ref", "HEAD"))

    def test_1c_the_message_names_directory_branch_and_short_head(self):
        found = [{"dir": "hrse2-x-impl", "branch": "feat/x", "head": "abcdef123", "label": "no PR"}]
        text = sw.message(REPO, "f" * 40, found, 0)
        self.assertIn("hrse2-x-impl (feat/x @ abcdef123): no PR", text)
        self.assertIn(f"`main` of {REPO} moved to fffffffff", text)

    def test_1e_the_message_names_lane1_rebase_not_a_default_rework(self):
        """harmonic-forge#1677: the closing advice routes a rebase to R-0390's
        lane1-rebase; harmonic-forge#2303: a conflict too. Sticky-wicket patch: the
        closing line is compared whole, against a path built independently of the hook."""
        found = [{"dir": "hrse2-x-impl", "branch": "feat/x", "head": "abcdef123", "label": "no PR"}]
        text = sw.message(REPO, "f" * 40, found, 0)
        # pass 2 survivor 2: the path is derived here, not read back from the hook.
        tool = Path(__file__).resolve().parents[2] / "tools" / "lane" / "lane1_rebase.py"
        self.assertTrue(tool.is_file())
        self.assertEqual(sw.LANE1_REBASE, tool)
        # pass 2 survivor 1: the whole closing line, written out; only the path is filled in.
        self.assertEqual(
            text.splitlines()[-1],
            "Any queued post that cites one of these SHAs will be refused; dry-run every "
            "queued post before posting any of them. The rebase of a Lane 2 branch is "
            f"Lane 1's own action (R-0390): run `python3 {tool} --check <repo-dir> "
            f"<issue> <branch>`, then `python3 {tool} <repo-dir> <issue> <branch>`. "
            "On exit 2 (a conflict) Lane 1 resolves it: rerun with `--keep-conflict` first and "
            "follow what it prints. Post a rebase rework only when the branch needs work outside "
            "the conflicting files, or on exit 3 (the local branch cannot be moved: name the two SHAs). "
            "On any other non-zero exit (1, 4, 5 or 6) act on the named reason. "
            "`lane1-rebase` accepts Lane 2 branches only and exits 4 on a tooling-exception "
            "issue, so such a branch is rebased by whichever lane implements it.")
        self.assertEqual(text.count("rework"), 1)
        self.assertNotIn("mise run", text)
        # pass 2 survivor 3: argument order, against the tool's own usage line.
        commands = [c for c in re.findall(r"`([^`]*)`", text) if c.startswith("python3 ")]
        self.assertEqual([shlex.split(c) for c in commands], [
            ["python3", str(tool), "--check", "<repo-dir>", "<issue>", "<branch>"],
            ["python3", str(tool), "<repo-dir>", "<issue>", "<branch>"],
        ])
        self.assertRegex(tool.read_text(), r"\[--check [^\]]*\]\s+<repo-dir> <issue> <branch>")

    def test_1d_a_git_error_on_the_head_check_is_an_error_not_behind(self):
        """Pass 2, survivor 4: rev-parse exits 128 for a broken repo, 1 for a missing
        commit; only 1 means behind."""
        self.clone("hrse2-1d-impl")
        new = self.advance_main()

        def broken(cmd, **kwargs):
            if cmd[0] == "git" and "rev-parse" in cmd and "--verify" in cmd:
                return subprocess.CompletedProcess(cmd, 128, "", "fatal: broken")
            return FakeRunner(new)(cmd, **kwargs)

        found, timed_out, errors = sw.stale_worktrees(REPO, new, self.root, self.deadline(), broken)
        self.assertEqual((found, timed_out, errors), ([], 0, 1))

    def test_2_a_head_in_a_closed_pr_is_skipped(self):
        path = self.clone("hrse2-2-impl")
        new = self.advance_main()
        head = git(path, "rev-parse", "HEAD")
        runner = FakeRunner(new, {head: (0, json.dumps([{"number": 9, "state": "closed"}]))})
        found, _, _ = sw.stale_worktrees(REPO, new, self.root, self.deadline(), runner)
        self.assertEqual(found, [])

    def test_3_a_worktree_containing_the_new_head_is_not_named(self):
        new = self.advance_main()
        self.clone("hrse2-3-impl")
        found, _, _ = sw.stale_worktrees(REPO, new, self.root, self.deadline(), FakeRunner(new))
        self.assertEqual(found, [])

    def test_4_a_worktree_on_another_repo_is_not_named(self):
        self.clone("forge-4-impl", "https://github.com/vitalharmony/harmonic-forge.git")
        new = self.advance_main()
        found, timed_out, errors = sw.stale_worktrees(REPO, new, self.root, self.deadline(), FakeRunner(new))
        self.assertEqual((found, timed_out, errors), ([], 0, 0))

    def test_9_an_unpushed_head_answered_422_is_named_unpushed(self):
        path = self.clone("hrse2-9-impl")
        new = self.advance_main()
        runner = FakeRunner(new, {git(path, "rev-parse", "HEAD"): (422, "")})
        found, _, _ = sw.stale_worktrees(REPO, new, self.root, self.deadline(), runner)
        self.assertEqual(found[0]["label"], "no PR (unpushed)")

    def test_open_pr_is_named_with_its_number(self):
        path = self.clone("hrse2-o-impl")
        new = self.advance_main()
        runner = FakeRunner(new, {git(path, "rev-parse", "HEAD"):
                                  (0, json.dumps([{"number": 7, "state": "open"}]))})
        found, _, _ = sw.stale_worktrees(REPO, new, self.root, self.deadline(), runner)
        self.assertEqual(found[0]["label"], "PR #7 open")

    def test_10_a_spent_deadline_counts_unchecked_and_still_reports(self):
        self.clone("hrse2-10-impl")
        new = self.advance_main()
        found, timed_out, errors = sw.stale_worktrees(REPO, new, self.root, time.monotonic() - 1,
                                                      FakeRunner(new))
        self.assertEqual((found, timed_out, errors), ([], 1, 0))
        self.assertIn("1 worktree(s) were not checked", sw.message(REPO, new, found, timed_out))

    def test_11_an_unreadable_origin_is_an_error_not_a_timeout_and_not_reported(self):
        """Preclose pass 1, survivor 1: an origin-less worktree is counted as an
        error, never as 'not checked before the time limit', and on its own
        makes the hook say nothing."""
        path = self.clone("hrse2-11-impl")
        git(path, "remote", "remove", "origin")
        new = self.advance_main()
        found, timed_out, errors = sw.stale_worktrees(REPO, new, self.root, self.deadline(),
                                                      FakeRunner(new))
        self.assertEqual((found, timed_out, errors), ([], 0, 1))
        self.assertIsNone(sw.message(REPO, new, found, timed_out))

    def test_11b_an_origin_less_worktree_does_not_speak_on_an_unrelated_merge(self):
        path = self.clone("other-11b")
        git(path, "remote", "remove", "origin")
        new = self.advance_main()
        err = io.StringIO()
        with redirect_stderr(err):
            text = sw.warn(f"gh pr merge 1 --repo {REPO}", None, self.root, FakeRunner(new))
        self.assertIsNone(text)
        self.assertIn("could not be read", err.getvalue())


class Warn(Fixture):
    def test_5_a_merge_that_did_not_land_says_nothing(self):
        self.clone("hrse2-5-impl")
        new = self.advance_main()
        self.assertIsNone(sw.warn(f"gh pr merge 5 --repo {REPO} --squash", None,
                                  self.root, FakeRunner(new, merged=False)))

    def test_5b_the_landed_read_is_bounded_by_the_scan_deadline(self):
        """Preclose pass 1, survivor 2: the merge-landed read goes through `_gh`
        with the time left, not batch_auth's fixed 30 s, and a spent deadline
        makes no call at all."""
        runner = FakeRunner("0" * 40)
        self.assertTrue(sw.landed(REPO, 5, time.monotonic() + 15, runner))
        self.assertLessEqual(runner.timeouts[-1], 15)
        spent = FakeRunner("0" * 40)
        self.assertFalse(sw.landed(REPO, 5, time.monotonic() - 1, spent))
        self.assertEqual(spent.gh_calls, [])

    def test_6_a_non_merge_command_makes_no_call(self):
        runner = FakeRunner("0" * 40)
        self.assertIsNone(sw.warn("git status", None, self.root, runner))
        self.assertEqual(runner.gh_calls, [])

    def test_7_a_bare_merge_takes_its_repo_from_cwd(self):
        """Preclose pass 1, survivor 4: the cwd's origin is read under the scan's
        own deadline, never through batch_auth.cwd_repo's PreToolUse budget."""
        checkout = self.clone("hrse2-7-impl")
        new = self.advance_main()
        with mock.patch.object(sw.batch_auth, "cwd_repo",
                               side_effect=AssertionError("must not be called")):
            text = sw.warn("gh pr merge 7 --squash", str(checkout), self.root, FakeRunner(new))
        self.assertIn("hrse2-7-impl", text)

    def test_7b_a_bare_merge_needs_no_pretooluse_budget(self):
        checkout = self.clone("hrse2-7b-impl")
        new = self.advance_main()
        with mock.patch.object(sw.batch_auth, "_hook_seconds_left", return_value=0.0):
            text = sw.warn("gh pr merge 7 --squash", str(checkout), self.root, FakeRunner(new))
        self.assertIn("hrse2-7b-impl", text)

    def test_7c_an_unparsed_merge_form_is_reported_on_stderr_not_resolved(self):
        """Pass 2, survivor 1 (scope cut): a PR URL or a branch name is not resolved."""
        checkout = self.clone("hrse2-7c-impl")
        new = self.advance_main()
        for command in ("gh pr merge https://github.com/vitalharmony/hrse/pull/5 --squash",
                        "gh pr merge feat/x --squash"):
            runner, err = FakeRunner(new), io.StringIO()
            with redirect_stderr(err):
                self.assertIsNone(sw.warn(command, str(checkout), self.root, runner))
            self.assertIn("merge target not resolved", err.getvalue())
            self.assertEqual(runner.gh_calls, [])

    def test_7e_an_undecided_non_merge_call_is_skipped_silently(self):
        """harmonic-forge#1497: a leading-flag call BATCH cannot decide is not a merge here."""
        checkout = self.clone("hrse2-7e-impl")
        new = self.advance_main()
        runner, err = FakeRunner(new), io.StringIO()
        with redirect_stderr(err):
            # `warn` reads only a command that mentions "merge".
            self.assertIsNone(sw.warn("gh -R o/r pr view 5 --json mergeable", str(checkout), self.root, runner))
        self.assertEqual(err.getvalue(), "")
        self.assertEqual(runner.gh_calls, [])

    def test_7d_a_repo_flag_the_parser_missed_never_becomes_the_cwd_repo(self):
        """Pass 2, survivor 3: `--repo=` and attached `-R` forms do not fall back to cwd."""
        checkout = self.clone("hrse2-7d-impl")
        new = self.advance_main()
        for command in ("gh pr merge 123 --repo=other/repo --squash",
                        "gh pr merge 123 -Rother/repo --squash"):
            runner, err = FakeRunner(new), io.StringIO()
            with redirect_stderr(err):
                text = sw.warn(command, str(checkout), self.root, runner)
            self.assertNotIn(f"repos/{REPO}/pulls/123", [c[2] for c in runner.gh_calls])
            if text is not None:
                self.assertNotIn(REPO, text)

    def test_13_a_failed_main_read_says_nothing(self):
        self.clone("hrse2-13-impl")
        self.advance_main()

        def runner(cmd, **kwargs):
            if cmd[0] == "gh" and "/pulls/" in cmd[2]:
                return subprocess.CompletedProcess(cmd, 0, "true\n", "")
            if cmd[0] == "gh":
                return subprocess.CompletedProcess(cmd, 1, "", "boom")
            return subprocess.run(cmd, **kwargs)

        self.assertIsNone(sw.warn(f"gh pr merge 13 --repo {REPO}", None, self.root, runner))


class HookWiring(unittest.TestCase):
    COMMAND = "gh pr merge 1 --repo x/y"

    def _main(self, warn_side_effect=None, warn_value=None):
        payload = {"tool_name": "Bash", "tool_input": {"command": self.COMMAND}, "cwd": "/c"}
        out, err = io.StringIO(), io.StringIO()
        order: list[str] = []

        def warn(command, cwd):
            order.append("warn")
            if warn_side_effect:
                raise warn_side_effect
            return warn_value

        with mock.patch.object(batch_consume.batch_auth, "consume",
                               side_effect=lambda c: order.append("consume")) as consume, \
                mock.patch.object(batch_consume.batch_auth, "has_close_or_merge", return_value=True), \
                mock.patch.object(batch_consume.batch_auth, "prune_now",
                                  side_effect=lambda: order.append("prune")) as prune, \
                mock.patch.object(batch_consume, "_retire_closed_imc"), \
                mock.patch.object(sw, "warn", side_effect=warn), \
                mock.patch.object(sys, "stdin", io.StringIO(json.dumps(payload))), \
                redirect_stdout(out), redirect_stderr(err):
            batch_consume.main()
        return out.getvalue(), err.getvalue(), consume, prune, order

    def test_8_an_exception_is_one_stderr_line_and_the_bookkeeping_still_ran(self):
        out, err, consume, prune, order = self._main(warn_side_effect=RuntimeError("x"))
        self.assertEqual(out, "")
        self.assertEqual(len(err.strip().splitlines()), 1)
        consume.assert_called_once_with(self.COMMAND)
        prune.assert_called_once()

    def test_8b_bookkeeping_runs_first_with_the_real_command(self):
        """Preclose pass 1, survivor 5: consume gets the command itself, and
        consume and prune both finish before the scan starts."""
        _, _, consume, _, order = self._main(warn_value=None)
        consume.assert_called_once_with(self.COMMAND)
        self.assertEqual(order, ["consume", "prune", "warn"])

    def test_12_stdout_is_exactly_one_json_object(self):
        out, _, _, _, _ = self._main(warn_value="main moved")
        parsed = json.loads(out)
        self.assertEqual(parsed["hookSpecificOutput"]["additionalContext"], "main moved")
        self.assertEqual(parsed["hookSpecificOutput"]["hookEventName"], "PostToolUse")


if __name__ == "__main__":
    unittest.main()
