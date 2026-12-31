"""harmonic-forge#1018: Lane 1's own rebase of a Lane 2 branch.

Every case runs against a temporary bare origin plus clones; nothing touches
a real repo. The two network reads (newest lane marker, issue labels) are
stubbed."""
import contextlib
import io
import json
import os
import fcntl
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parent))
import lane1_rebase

real_run_task = lane1_rebase.run_task

BRANCH = "feat/7-thing"
ISSUE = 7


def sh(cwd, *args, check=True):
    proc = subprocess.run(["git", "-C", str(cwd), *args], capture_output=True, text=True)
    if check and proc.returncode:
        raise AssertionError(f"git {args} failed: {proc.stderr}")
    return proc.stdout.strip()


def commit(cwd, name, content, msg):
    Path(cwd, name).write_text(content)
    sh(cwd, "add", name)
    sh(cwd, "commit", "-q", "-m", msg)
    return sh(cwd, "rev-parse", "HEAD")


class _Fixture(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.tmp = Path(tmp.name)
        self.env = mock.patch.dict(os.environ, {
            "GIT_AUTHOR_NAME": "t", "GIT_AUTHOR_EMAIL": "t@example.com",
            "GIT_COMMITTER_NAME": "t", "GIT_COMMITTER_EMAIL": "t@example.com",
            "GIT_CONFIG_GLOBAL": "/dev/null", "GIT_CONFIG_NOSYSTEM": "1",
            "LANE1_REBASE_WORKTREES": str(self.tmp / "worktrees"),
        })
        self.env.start()
        self.addCleanup(self.env.stop)
        # harmonic-forge#1215: the rebase fixtures test the rebase, not the
        # preflight gate; an inherited session id would make them depend on
        # whatever receipts the calling session holds. Preflight is tested below.
        os.environ.pop("CLAUDE_CODE_SESSION_ID", None)
        # harmonic-forge#1291 (operator ruling 2026-11-19): a blank session is the
        # no-session bucket, never a skip, so removing the session id no longer
        # turns the precheck off. Stub the tool-side check for this scope instead.
        import unittest.mock as _pf_mock
        _pf = _pf_mock.patch("_preflight.require", return_value=None)
        _pf.start()
        self.addCleanup(_pf.stop)
        self._preflight_stub = _pf  # the precheck's own tests stop it
        self.origin = self.tmp / "origin.git"
        subprocess.run(["git", "init", "-q", "--bare", "-b", "main", str(self.origin)], check=True)
        self.repo = self.tmp / "repo"
        subprocess.run(["git", "clone", "-q", str(self.origin), str(self.repo)],
                       check=True, capture_output=True)
        sh(self.repo, "checkout", "-q", "-b", "main")
        commit(self.repo, "base.txt", "base\n", "base")
        sh(self.repo, "push", "-q", "origin", "main")
        sh(self.repo, "checkout", "-q", "-b", BRANCH)
        self.branch_sha = commit(self.repo, "feature.txt", "feature\n", "feature")
        sh(self.repo, "push", "-q", "origin", BRANCH)
        sh(self.repo, "checkout", "-q", "main")
        self.impl = self.tmp / "impl"
        sh(self.repo, "worktree", "add", "-q", str(self.impl), BRANCH)
        self.other = self.tmp / "other"
        subprocess.run(["git", "clone", "-q", str(self.origin), str(self.other)],
                       check=True, capture_output=True)
        self.marker = mock.patch.object(lane1_rebase, "newest_lane_marker", return_value="l2.done")
        self.labels = mock.patch.object(lane1_rebase, "issue_labels", return_value={"bug"})
        self.marker.start()
        self.labels.start()
        self.addCleanup(self.marker.stop)
        self.addCleanup(self.labels.stop)

    def advance_main(self, name="main.txt", content="main\n"):
        sh(self.other, "checkout", "-q", "main")
        sh(self.other, "pull", "-q", "origin", "main")
        sha = commit(self.other, name, content, "main moves")
        sh(self.other, "push", "-q", "origin", "main")
        return sha

    def origin_branch(self):
        return sh(self.origin, "rev-parse", f"refs/heads/{BRANCH}")

    def local_branch(self):
        return sh(self.repo, "rev-parse", f"refs/heads/{BRANCH}")

    def run_main(self):
        return lane1_rebase.main([str(self.repo), str(ISSUE), BRANCH])

    def prep_left(self):
        return lane1_rebase.prep_path(str(self.repo), ISSUE).exists()

    def read_bodies(self):
        """Lift the marker stub: `self.bodies` is the issue's thread."""
        self.marker.stop()
        self.bodies = []
        thread = lane1_rebase._thread()
        for patcher in (mock.patch.object(thread, "comments",
                                          side_effect=lambda *a: [_c(n, b) for n, b in enumerate(self.bodies)]),
                        mock.patch.object(lane1_rebase, "repo_slug", return_value="o/r")):
            patcher.start()
            self.addCleanup(patcher.stop)

    def record(self):
        return lane1_rebase.read_receipt(str(self.repo), ISSUE)

class CheckPreflightTest(_Fixture):
    """harmonic-forge#1215 AC1: `--check` is a read-only, digest-bound preflight."""

    def setUp(self):
        super().setUp()
        self._preflight_stub.stop()  # these test the precheck itself
        os.environ["CLAUDE_CODE_SESSION_ID"] = "test-session-1215"
        os.environ["PREFLIGHT_RECEIPT_DIR"] = str(self.tmp / "receipts")
        # harmonic-forge#1291: only lane1_rebase itself (argv[0]) writes its receipt.
        argv0 = mock.patch.object(sys, "argv", [str(Path(lane1_rebase.__file__).resolve())])
        argv0.start()
        self.addCleanup(argv0.stop)
        self.addCleanup(os.environ.pop, "CLAUDE_CODE_SESSION_ID", None)
        self.addCleanup(os.environ.pop, "PREFLIGHT_RECEIPT_DIR", None)

    def check(self):
        out = io.StringIO()
        with contextlib.redirect_stdout(out):
            code = lane1_rebase.main(["--check", str(self.repo), str(ISSUE), BRANCH])
        return code, out.getvalue()

    def refs(self):
        return sh(self.repo, "for-each-ref", "--format=%(refname) %(objectname)")

    def test_check_moves_no_ref_takes_no_lock_and_prunes_nothing(self):
        self.advance_main()
        before = self.refs()
        stale = lane1_rebase.prep_path(str(self.repo), ISSUE)
        stale.mkdir(parents=True)
        with mock.patch.object(lane1_rebase, "fetch", side_effect=AssertionError("fetched")), \
             mock.patch.object(lane1_rebase.fcntl, "flock", side_effect=AssertionError("locked")):
            code, out = self.check()
        self.assertEqual(code, 0, out)
        self.assertIn("would-rebase", out)
        self.assertIn("unchecked:", out)
        self.assertEqual(self.refs(), before)
        self.assertTrue(stale.exists())

    def test_check_unlocks_exactly_the_checked_run(self):
        self.advance_main()
        err = io.StringIO()
        with contextlib.redirect_stderr(err):
            self.assertEqual(self.run_main(), 1)
        self.assertIn("--check", err.getvalue())
        self.assertEqual(self.check()[0], 0)
        self.assertEqual(self.run_main(), 0)

    def test_help_does_not_unlock(self):
        with contextlib.redirect_stdout(io.StringIO()):
            lane1_rebase.main(["--help"])
        err = io.StringIO()
        with contextlib.redirect_stderr(err):
            self.assertEqual(self.run_main(), 1)
        self.assertIn("harmonic-forge#1291", err.getvalue())

    def test_a_push_after_check_needs_a_new_check(self):
        self.assertEqual(self.check()[0], 0)
        sh(self.impl, "commit", "-q", "--allow-empty", "-m", "lane 2 pushes again")
        sh(self.impl, "push", "-q", "origin", BRANCH)
        err = io.StringIO()
        with contextlib.redirect_stderr(err):
            self.assertEqual(self.run_main(), 1)
        self.assertIn("harmonic-forge#1291", err.getvalue())

    def test_a_package_json_conflict_is_listed_with_no_label(self):
        """pass 1 survivor 2: merge-tree's messages are not conflict paths."""
        (self.impl / "package.json").write_text('{\n  "version": "1.0.1"\n}\n')
        sh(self.impl, "add", "package.json"); sh(self.impl, "commit", "-qm", "branch version")
        sh(self.impl, "push", "-q", "origin", BRANCH)
        self.advance_main("package.json", '{\n  "version": "1.0.2"\n}\n')
        sh(self.repo, "fetch", "-q", "origin")
        code, out = self.check()
        self.assertEqual(code, 0, out)
        self.assertIn("[lane1-rebase --check] conflicts: package.json", out.splitlines())
        self.assertNotIn("Auto-merging", out)

    def test_a_main_move_after_check_needs_a_new_check(self):
        """pass 2 survivor 1: the receipt is bound to origin/main's SHA too."""
        self.advance_main()
        self.assertEqual(self.check()[0], 0)
        self.advance_main("later.txt", "main moved\n")
        err = io.StringIO()
        with contextlib.redirect_stderr(err):
            self.assertEqual(self.run_main(), 1)
        self.assertIn("harmonic-forge#1291", err.getvalue())

    def test_run_refuses_a_main_check_never_saw(self):
        """pass 2 survivor 1: the run acts only on the --check main."""
        self.advance_main()
        with self.assertRaises(lane1_rebase.Exit) as caught:
            lane1_rebase.run(str(self.repo), ISSUE, BRANCH, checked_main="0" * 40)
        self.assertEqual(caught.exception.code, 4)

    def test_merge_tree_error_records_nothing(self):
        """pass 1 survivor 3: an execution error is not 'none predicted'."""
        real = lane1_rebase.git
        def failing(cwd, *args, **kw):
            if args[:1] == ("merge-tree",):
                return subprocess.CompletedProcess(args, 128, "", "fatal: bad object")
            return real(cwd, *args, **kw)
        with mock.patch.object(lane1_rebase, "git", side_effect=failing):
            code, out = self.check()
        self.assertEqual(code, 1)
        self.assertIn("merge-tree failed", out)
        self.assertFalse((self.tmp / "receipts").exists())

    def test_run_refuses_a_head_check_never_saw(self):
        """pass 1 survivor 4: the run acts only on the --check head."""
        self.advance_main()
        with self.assertRaises(lane1_rebase.Exit) as caught:
            lane1_rebase.run(str(self.repo), ISSUE, BRANCH, checked="0" * 40)
        self.assertEqual(caught.exception.code, 4)

    def test_failed_precondition_records_nothing(self):
        with mock.patch.object(lane1_rebase, "newest_lane_marker", return_value="l1.rework"):
            code, out = self.check()
        self.assertEqual(code, 4)
        self.assertFalse((self.tmp / "receipts").exists())

    def test_check_names_every_failed_precondition(self):
        """harmonic-forge#1452 AC3; the exit code stays the first refusal's (the
        root's 4, not the label read's 1)."""
        with mock.patch.object(lane1_rebase, "newest_lane_marker", return_value="l1.rework"), \
                mock.patch.object(lane1_rebase, "issue_labels", side_effect=lane1_rebase.Exit(1, "labels unread")), \
                mock.patch.object(lane1_rebase, "lane3_open_on", side_effect=lane1_rebase.Exit(1, "gates unread")), \
                mock.patch.object(lane1_rebase, "worktrees_root", side_effect=lane1_rebase.Exit(4, "root unset")):
            code, out = self.check()
        self.assertEqual(code, 4)
        for part in ("root unset", "newest lane marker", "labels unread", "gates unread"):
            self.assertIn(part, out)

    def test_an_unresolved_branch_does_not_hide_the_other_preconditions(self):
        out = io.StringIO()
        with mock.patch.object(lane1_rebase, "newest_lane_marker", return_value="l1.rework"), \
                mock.patch.object(lane1_rebase, "issue_labels", return_value={"tooling-exception"}), \
                mock.patch.object(lane1_rebase, "worktrees_root", side_effect=lane1_rebase.Exit(4, "root unset")), \
                contextlib.redirect_stdout(out):
            code = lane1_rebase.main(["--check", str(self.repo), str(ISSUE), f"feat/{ISSUE}-mistyped"])
        self.assertEqual(code, 1)  # the unresolved ref's own code
        for part in ("did not resolve", "root unset", "newest lane marker", "is tooling-exception"):
            self.assertIn(part, out.getvalue())
        self.assertFalse((self.tmp / "receipts").exists())

    def test_every_open_gate_on_the_head_is_named(self):
        found = []
        for name in ("gate-a", "gate-b"):
            sh(self.repo, "worktree", "add", "-q", "--detach", str(self.tmp / name), self.branch_sha)
            git_dir = Path(sh(self.tmp / name, "rev-parse", "--absolute-git-dir"))
            (git_dir / "LANE3_ACTIVE").write_text("1\n")
            found.append(str(self.tmp / name))
        code, out = self.check()
        self.assertEqual(code, 4)
        for path in found:
            self.assertIn(path, out)


class Lane1RebaseTest(_Fixture):
    def test_clean_rebase_pushes_and_moves_impl_worktree(self):
        main_sha = self.advance_main()
        self.assertEqual(self.run_main(), 0)
        new = self.origin_branch()
        self.assertNotEqual(new, self.branch_sha)
        self.assertEqual(subprocess.run(["git", "-C", str(self.repo), "merge-base",
                                         "--is-ancestor", main_sha, new]).returncode, 0)
        self.assertEqual(self.local_branch(), new)
        self.assertEqual(sh(self.impl, "rev-parse", "HEAD"), new)
        self.assertFalse(self.prep_left())

    def test_conflict_exits_2_and_pushes_nothing(self):
        self.advance_main("feature.txt", "conflicting\n")
        self.assertEqual(self.run_main(), 2)
        self.assertEqual(self.origin_branch(), self.branch_sha)
        self.assertEqual(self.local_branch(), self.branch_sha)
        self.assertFalse(self.prep_left())
        # The prep worktree's rebase was aborted, not left mid-rebase: a
        # re-run reaches the conflict again rather than a stale-state error.
        self.assertEqual(self.run_main(), 2)

    def test_lease_mismatch_does_not_push(self):
        self.advance_main()
        real_fetch = lane1_rebase.fetch

        def fetch_then_race(repo_dir, branch):
            real_fetch(repo_dir, branch)
            sh(self.other, "fetch", "-q", "origin", BRANCH)
            sh(self.other, "checkout", "-q", "-b", "race", f"origin/{BRANCH}")
            commit(self.other, "race.txt", "race\n", "lane 2 pushed meanwhile")
            sh(self.other, "push", "-q", "origin", f"race:{BRANCH}")

        with mock.patch.object(lane1_rebase, "fetch", side_effect=fetch_then_race):
            self.assertEqual(self.run_main(), 1)
        racer = sh(self.other, "rev-parse", "race")
        self.assertEqual(self.origin_branch(), racer)
        self.assertEqual(self.local_branch(), self.branch_sha)
        self.assertFalse(self.prep_left())

    def test_branch_not_checked_out_update_ref(self):
        sh(self.repo, "worktree", "remove", str(self.impl))
        self.advance_main()
        self.assertEqual(self.run_main(), 0)
        self.assertEqual(self.local_branch(), self.origin_branch())
        self.assertNotEqual(self.local_branch(), self.branch_sha)

    def test_dirty_impl_worktree_exits_3(self):
        self.advance_main()
        Path(self.impl, "feature.txt").write_text("uncommitted\n")
        self.assertEqual(self.run_main(), 3)
        self.assertEqual(self.local_branch(), self.branch_sha)
        self.assertEqual(Path(self.impl, "feature.txt").read_text(), "uncommitted\n")

    def test_rerun_after_crash_completes(self):
        self.advance_main()
        with mock.patch.object(lane1_rebase, "move_local_ref",
                               side_effect=RuntimeError("crash after push")):
            with self.assertRaises(RuntimeError):
                self.run_main()
        pushed = self.origin_branch()
        self.assertNotEqual(pushed, self.branch_sha)
        self.assertEqual(self.local_branch(), self.branch_sha)
        self.assertFalse(self.prep_left())
        # The re-run takes the already-contains-main shortcut: no second
        # rebase, no second push, only the local-ref step.
        with mock.patch.object(lane1_rebase, "rebase_and_push",
                               wraps=lane1_rebase.rebase_and_push) as rebased:
            self.assertEqual(self.run_main(), 0)
        rebased.assert_not_called()
        self.assertEqual(self.origin_branch(), pushed)
        self.assertEqual(self.local_branch(), pushed)

    def test_pre_push_refusal_exits_5(self):
        self.advance_main()
        hooks = Path(sh(self.repo, "rev-parse", "--git-common-dir"))
        hooks = (hooks if hooks.is_absolute() else self.repo / hooks) / "hooks"
        hooks.mkdir(exist_ok=True)
        hook = hooks / "pre-push"
        hook.write_text("#!/bin/sh\necho 'pre-push: no receipt' >&2\nexit 1\n")
        hook.chmod(0o755)
        self.assertEqual(self.run_main(), 5)
        self.assertEqual(self.origin_branch(), self.branch_sha)
        self.assertEqual(self.local_branch(), self.branch_sha)
        self.assertFalse(self.prep_left())

    def test_not_l2_done_exits_4(self):
        self.advance_main()
        with mock.patch.object(lane1_rebase, "newest_lane_marker", return_value="l1.rework"):
            self.assertEqual(self.run_main(), 4)
        self.assertEqual(self.origin_branch(), self.branch_sha)

    def test_tooling_exception_exits_4(self):
        self.advance_main()
        with mock.patch.object(lane1_rebase, "issue_labels", return_value={"tooling-exception"}):
            self.assertEqual(self.run_main(), 4)
        self.assertEqual(self.origin_branch(), self.branch_sha)

    def test_open_lane3_gate_on_old_sha_exits_4(self):
        self.advance_main()
        gate = self.tmp / "gate"
        sh(self.repo, "worktree", "add", "-q", "--detach", str(gate), self.branch_sha)
        Path(sh(gate, "rev-parse", "--absolute-git-dir"), "LANE3_ACTIVE").touch()
        self.assertEqual(self.run_main(), 4)
        self.assertEqual(self.origin_branch(), self.branch_sha)


class PrecloseFixTests(unittest.TestCase):
    """harmonic-forge#1018 preclose pass 1: real markers, branch ownership, one run per issue."""

    def test_real_l2_completion_marker_is_l2_done(self):
        body = "## L2D\n\n<!-- l1-post v1; kind=completion; posted-by=LANE2 -->"
        thread = lane1_rebase._thread()
        with mock.patch.object(thread, "comments", return_value=[{"body": body}]), \
                mock.patch.object(lane1_rebase, "repo_slug", return_value="o/r"):
            self.assertEqual(lane1_rebase.newest_lane_marker("/x", 7), "l2.done")

    def _marker_after(self, *footers):
        bodies = [{"body": "## L2D\n\n<!-- l1-post v1; kind=completion; posted-by=LANE2 -->"}]
        bodies += [{"body": f"## x\n\n<!-- l1-post v1; kind={k}; sha=a; body-sha256=b -->"} for k in footers]
        thread = lane1_rebase._thread()
        with mock.patch.object(thread, "comments", return_value=bodies), \
                mock.patch.object(lane1_rebase, "repo_slug", return_value="o/r"):
            return lane1_rebase.newest_lane_marker("/x", 7)

    def test_lane1_ready_and_ae_after_l2d_keep_it_rebaseable(self):
        self.assertEqual(self._marker_after("ready-for-l3", "ae", "sweep"), "l2.done")

    def test_lane1_rework_after_l2d_blocks(self):
        self.assertNotEqual(self._marker_after("ready-for-l3", "rework"), "l2.done")

    def test_branch_of_another_issue_exits_4(self):
        with self.assertRaises(lane1_rebase.Exit) as caught:
            lane1_rebase.check_preconditions("/x", 7, "feat/1016-other", "a" * 40)
        self.assertEqual(caught.exception.code, 4)

    def test_concurrent_run_exits_1(self):
        with tempfile.TemporaryDirectory() as tmp:
            # _run_locked is stubbed to succeed, so only the lock can make run() exit 1.
            # harmonic-forge#1529: run() reads the worktrees root once, first.
            with mock.patch.object(lane1_rebase, "worktrees_root", return_value=Path(tmp)), \
                    mock.patch.object(lane1_rebase, "prep_path", return_value=Path(tmp) / "r-7-prep"), \
                    mock.patch.object(lane1_rebase, "_run_locked", return_value="ran"):
                self.assertEqual(lane1_rebase.run("/x", 7, "feat/7-thing"), "ran")
                lock = open(Path(tmp) / "r-7-prep.lock", "w")
                self.addCleanup(lock.close)
                fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
                with self.assertRaises(lane1_rebase.Exit) as caught:
                    lane1_rebase.run("/x", 7, "feat/7-thing")
                self.assertEqual(caught.exception.code, 1)


L2D = "## L2D\n\n<!-- l1-post v1; kind=completion; posted-by=LANE2 -->"


def gate(verdict, sha, footer="kind=gate-result; posted-by=LANE3", in_heading=False):
    head = f"## Lane 3 Gate Results \u2014 {verdict}"
    if in_heading:
        return f"{head} at `{sha}`\n\nTCs ran.\n\n<!-- l1-post v1; {footer} -->"
    return f"{head}\n\nHead-SHA: `{sha}`\n\n<!-- l1-post v1; {footer} -->"


REWORK = "## x\n\n<!-- l1-post v1; kind=rework; sha=a; body-sha256=b -->"


def _c(n, body):
    """A fetched comment: GitHub always returns an id and both timestamps, and
    `watch_lane_posts.grants` requires them (harmonic-forge#1694 reforge)."""
    return {"id": 100 + n, "body": body, "created_at": "2026-11-30T00:00:00Z",
            "updated_at": "2026-11-30T00:00:00Z"}


class PassPreconditionTests(_Fixture):
    """harmonic-forge#1034: a Lane 3 PASS on the branch head is rebaseable.
    The setUp marker stub is lifted; real bodies run the verdict/SHA readers."""

    def setUp(self):
        super().setUp()
        self.read_bodies()

    def test_a_pass_on_head_rebases_and_pushes(self):
        self.bodies = [L2D, gate("PASS", self.branch_sha[:8], in_heading=True)]
        self.advance_main()
        self.assertEqual(self.run_main(), 0)
        self.assertNotEqual(self.origin_branch(), self.branch_sha)
        self.assertEqual(self.local_branch(), self.origin_branch())

    def test_b_fail_exits_4(self):
        self.bodies = [L2D, gate("FAIL", self.branch_sha)]
        self.advance_main()
        self.assertEqual(self.run_main(), 4)
        self.assertEqual(self.origin_branch(), self.branch_sha)

    def test_c_pass_on_other_sha_exits_4(self):
        self.bodies = [L2D, gate("PASS", "0123456789abcdef0123456789abcdef01234567")]
        self.advance_main()
        self.assertEqual(self.run_main(), 4)
        self.assertEqual(self.origin_branch(), self.branch_sha)

    def test_d_pass_then_rework_exits_4(self):
        self.bodies = [L2D, gate("PASS", self.branch_sha), REWORK]
        self.advance_main()
        self.assertEqual(self.run_main(), 4)
        self.assertEqual(self.origin_branch(), self.branch_sha)

    def _crash_after_push(self):
        self.bodies = [L2D, gate("PASS", self.branch_sha)]
        self.advance_main()
        with mock.patch.object(lane1_rebase, "move_local_ref",
                               side_effect=RuntimeError("crash after push")):
            with self.assertRaises(RuntimeError):
                self.run_main()
        pushed = self.origin_branch()
        self.assertNotEqual(pushed, self.branch_sha)
        self.assertEqual(self.local_branch(), self.branch_sha)
        return pushed

    def test_f_rerun_after_crash_on_pass_path_completes(self):
        pushed = self._crash_after_push()
        self.assertEqual(self.run_main(), 0)
        self.assertEqual(self.origin_branch(), pushed)
        self.assertEqual(self.local_branch(), pushed)
        self.assertEqual(sh(self.impl, "rev-parse", "HEAD"), pushed)

    def test_f3_rerun_with_unpassed_commit_on_origin_exits_4(self):
        # preclose F1034 pass 1: origin carries the rebase of the PASS plus an
        # extra commit; the crash branch must not cover it.
        pushed = self._crash_after_push()
        sh(self.other, "fetch", "-q", "origin", BRANCH)
        sh(self.other, "checkout", "-q", "-B", "extra", f"origin/{BRANCH}")
        extra = commit(self.other, "unpassed.txt", "x\n", "not gated")
        sh(self.other, "push", "-q", "origin", f"extra:{BRANCH}")
        self.assertEqual(self.run_main(), 4)
        self.assertEqual(self.origin_branch(), extra)
        self.assertEqual(self.local_branch(), self.branch_sha)
        self.assertNotEqual(extra, pushed)

    def test_f2_rerun_with_local_at_third_sha_exits_3(self):
        # Operator ruling amending 6219927415 (sticky-wicket PATCH): the
        # local branch is no longer a PASS condition, so the receipt covers
        # the re-run and move_local_ref decides. A third local commit that
        # origin lacks is unpushed work: exit 3, both refs untouched.
        pushed = self._crash_after_push()
        third = commit(self.impl, "local-only.txt", "x\n", "local only")
        self.assertEqual(self.run_main(), 3)
        self.assertEqual(self.origin_branch(), pushed)
        self.assertEqual(self.local_branch(), third)

    def test_f14_rerun_with_local_merge_commit_exits_3(self):
        # Operator ruling F1034 option A: `git cherry` skips merges, so a
        # local merge with unique edits must be refused, not reset away.
        self._crash_after_push()
        sh(self.impl, "fetch", "-q", "origin", "main")
        sh(self.impl, "merge", "-q", "--no-ff", "--no-commit", "FETCH_HEAD")
        (self.impl / "merge-edit.txt").write_text("unique\n")
        sh(self.impl, "add", "merge-edit.txt")
        sh(self.impl, "commit", "-q", "-m", "merge main with unique edit")
        merge = self.local_branch()
        self.assertEqual(self.run_main(), 3)
        self.assertEqual(self.local_branch(), merge)

    # Reforge r2 (operator ruling, F1034): a gate report is recognized by
    # ALLOWLIST only -- footer kind=gate-result AND posted-by=LANE3.

    def test_e_l2d_then_lane_unset_fail_blocks(self):
        # F1694 epoch-1 sticky-wicket PATCH (survivor R, amended AC1): a FAIL
        # stamped posted-by=LANE-unset or LANE1 is a gate report whatever its
        # poster, as gate_ci and _fail_owed_to_l1 read it, so it blocks.
        self.advance_main()
        for poster in ("LANE-unset", "LANE1"):
            with self.subTest(poster=poster):
                self.bodies = [L2D, gate("FAIL", self.branch_sha,
                                         footer=f"kind=discussion; posted-by={poster}")]
                self.assertEqual(self.run_main(), 4)

    def test_e2_footerless_fail_exits_4(self):
        # A footer-less FAIL classifies by its heading as an l3 marker that
        # is not l2.done; refused without ever being read as a gate report.
        self.bodies = [L2D, gate("FAIL", self.branch_sha).rsplit("\n\n<!--", 1)[0]]
        self.advance_main()
        self.assertEqual(self.run_main(), 4)
        self.assertEqual(self.origin_branch(), self.branch_sha)

    def test_e3_footerless_pass_on_head_exits_4(self):
        self.bodies = [L2D, gate("PASS", self.branch_sha).rsplit("\n\n<!--", 1)[0]]
        self.advance_main()
        self.assertEqual(self.run_main(), 4)
        self.assertEqual(self.origin_branch(), self.branch_sha)

    def _quoting_pass_exits_4(self, footer, before):
        self.bodies = before + ["Earlier:\n\n" + gate("PASS", self.branch_sha, footer=footer)]
        self.advance_main()
        self.assertEqual(self.run_main(), 4)
        self.assertEqual(self.origin_branch(), self.branch_sha)

    def test_g_rework_quoting_a_pass_heading_exits_4(self):
        self._quoting_pass_exits_4("kind=rework; sha=a; body-sha256=b",
                                   [L2D, gate("PASS", self.branch_sha)])

    def test_g2_l2b_quoting_a_pass_heading_exits_4(self):
        self._quoting_pass_exits_4("kind=blocked; posted-by=LANE2", [L2D])

    def test_g3_l2s_quoting_a_pass_heading_exits_4(self):
        self._quoting_pass_exits_4("kind=plan; posted-by=LANE2", [L2D])

    def test_g4_lane1_discussion_quoting_a_pass_heading_exits_4(self):
        self._quoting_pass_exits_4("kind=discussion; posted-by=LANE1",
                                   [L2D, gate("FAIL", self.branch_sha)])

    def test_g5_gate_result_not_posted_by_lane3_exits_4(self):
        # Kill target for the posted-by=LANE3 condition: a gate-result footer
        # stamped by Lane 1 is not Lane 3's verdict.
        self._quoting_pass_exits_4("kind=gate-result; posted-by=LANE1",
                                   [L2D, gate("FAIL", self.branch_sha)])

    def test_g6_l2d_quoting_a_fail_heading_is_still_l2_done(self):
        self.bodies = [L2D.replace("## L2D", "## L2D\n\n" + gate(
            "FAIL", self.branch_sha).rsplit("\n\n<!--", 1)[0])]
        self.advance_main()
        self.assertEqual(self.run_main(), 0)

    def _replace_origin(self, build):
        sh(self.other, "fetch", "-q", "origin")
        sha = build()
        sh(self.other, "push", "-q", "-f", "origin", f"HEAD:{BRANCH}")
        return sha

    def test_f4_rerun_with_merge_commit_on_origin_exits_4(self):
        # F1034 pass 2 #2: origin is the PASS merged with main, and the merge
        # resolution adds an ungated file; no receipt names that SHA.
        self._crash_after_push()

        def build():
            sh(self.other, "checkout", "-q", "-B", "m", self.branch_sha)
            sh(self.other, "merge", "-q", "--no-commit", "origin/main")
            Path(self.other, "ungated.txt").write_text("x\n")
            sh(self.other, "add", "ungated.txt")
            sh(self.other, "commit", "-q", "-m", "merge")
            return sh(self.other, "rev-parse", "HEAD")
        merged = self._replace_origin(build)
        self.assertEqual(self.run_main(), 4)
        self.assertEqual(self.origin_branch(), merged)
        self.assertEqual(self.local_branch(), self.branch_sha)

    def test_f5_rerun_same_count_different_content_exits_4(self):
        # F1034 pass 2 #3: one commit on main, as the rebase would be, but
        # with different content.
        self._crash_after_push()

        def build():
            sh(self.other, "checkout", "-q", "-B", "s", "origin/main")
            return commit(self.other, "feature.txt", "different\n", "feature")
        other = self._replace_origin(build)
        self.assertEqual(self.run_main(), 4)
        self.assertEqual(self.origin_branch(), other)
        self.assertEqual(self.local_branch(), self.branch_sha)

    # Preclose F1034 reforge pass 1 #2: each receipt-match term isolated.

    def test_f6_rerun_pass_names_other_sha_than_receipt_exits_4(self):
        pushed = self._crash_after_push()
        self.bodies = [L2D, gate("PASS", "0123456789abcdef0123456789abcdef01234567")]
        self.assertEqual(self.run_main(), 4)
        self.assertEqual(self.origin_branch(), pushed)
        self.assertEqual(self.local_branch(), self.branch_sha)

    def test_f7_rerun_receipt_for_another_issue_exits_4(self):
        pushed = self._crash_after_push()
        path = lane1_rebase.receipt_path(str(self.repo), ISSUE)
        data = json.loads(path.read_text())
        data["issue"] = ISSUE + 1
        path.write_text(json.dumps(data))
        self.assertEqual(self.run_main(), 4)
        self.assertEqual(self.local_branch(), self.branch_sha)
        self.assertEqual(self.origin_branch(), pushed)

    def test_f8_double_crash_after_main_moves_completes(self):
        # Pass 1 #1: a re-rebase carries the passed SHA forward.
        first = self._crash_after_push()
        self.advance_main("main2.txt", "again\n")
        with mock.patch.object(lane1_rebase, "move_local_ref",
                               side_effect=RuntimeError("crash again")):
            with self.assertRaises(RuntimeError):
                self.run_main()
        second = self.origin_branch()
        self.assertNotEqual(second, first)
        self.assertEqual(self.run_main(), 0)
        self.assertEqual(self.local_branch(), second)
        self.assertEqual(self.record()["rebased_shas"], [first, second])

    def test_the_record_outlives_the_local_move(self):
        # harmonic-forge#2303 (hrse#3123): it was deleted here, and the second
        # rebase of the same PASS then exited 4.
        self.bodies = [L2D, gate("PASS", self.branch_sha)]
        self.advance_main()
        self.assertEqual(self.run_main(), 0)
        first = self.origin_branch()
        self.advance_main("main2.txt", "again\n")
        self.assertEqual(self.run_main(), 0)
        self.assertEqual(self.local_branch(), self.origin_branch())
        self.assertEqual(self.record(), {"issue": ISSUE, "passed_sha": self.branch_sha,
                                         "rebased_shas": [first, self.origin_branch()],
                                         "resolved_shas": []})

    def test_a_head_the_tool_did_not_make_still_exits_4(self):
        self.bodies = [L2D, gate("PASS", self.branch_sha)]
        self.advance_main()
        self.assertEqual(self.run_main(), 0)
        extra = commit(self.impl, "unpassed.txt", "x\n", "not gated")
        sh(self.impl, "push", "-q", "origin", BRANCH)
        self.advance_main("main2.txt", "again\n")
        self.assertEqual(self.run_main(), 4)
        self.assertEqual(self.origin_branch(), extra)

    def test_a_run_with_no_pass_deletes_the_record(self):
        self._crash_after_push()
        self.bodies = [L2D, gate("PASS", self.branch_sha), REWORK, L2D]
        self.assertEqual(self.run_main(), 0)
        self.assertIsNone(self.record())

    def test_a_new_pass_on_the_head_drops_the_old_record(self):
        pushed = self._crash_after_push()
        self.bodies = [L2D, gate("PASS", pushed)]
        self.assertEqual(self.run_main(), 0)
        self.assertIsNone(self.record())

    def test_a_record_from_before_resolved_shas_is_read(self):
        pushed = self._crash_after_push()
        lane1_rebase.receipt_path(str(self.repo), ISSUE).write_text(json.dumps(
            {"issue": ISSUE, "passed_sha": self.branch_sha, "rebased_shas": [pushed]}))
        self.assertEqual(self.run_main(), 0)
        self.assertEqual(self.local_branch(), pushed)

    # Sticky-wicket PATCH (F1034): receipt keyed by the PASS Head-SHA.

    def test_f9_new_pass_on_recorded_rebased_head_then_crash_completes(self):
        first = self._crash_after_push()  # stale receipt {A, [first]}
        self.bodies = [L2D, gate("PASS", first)]
        self.advance_main("main3.txt", "three\n")
        with mock.patch.object(lane1_rebase, "move_local_ref",
                               side_effect=RuntimeError("crash on new PASS")):
            with self.assertRaises(RuntimeError):
                self.run_main()
        second = self.origin_branch()
        self.assertNotEqual(second, first)
        receipt = lane1_rebase.read_receipt(str(self.repo), ISSUE)
        self.assertEqual(receipt["passed_sha"], first)
        self.assertEqual(receipt["rebased_shas"], [second])
        self.assertEqual(self.run_main(), 0)
        self.assertEqual(self.local_branch(), second)

    def test_f10_crash_between_local_move_and_record_settling_completes(self):
        self.bodies = [L2D, gate("PASS", self.branch_sha)]
        self.advance_main()
        with mock.patch.object(lane1_rebase, "_settle_record",
                               side_effect=RuntimeError("crash before settling")):
            with self.assertRaises(RuntimeError):
                self.run_main()
        pushed = self.origin_branch()
        self.assertEqual(self.local_branch(), pushed)
        self.assertEqual(self.run_main(), 0)
        self.assertEqual(self.local_branch(), pushed)
        self.assertEqual(self.record()["rebased_shas"], [pushed])

    def test_f11_receipt_names_other_passed_sha_exits_4(self):
        pushed = self._crash_after_push()
        path = lane1_rebase.receipt_path(str(self.repo), ISSUE)
        data = json.loads(path.read_text())
        data["passed_sha"] = "0123456789abcdef0123456789abcdef01234567"
        path.write_text(json.dumps(data))
        self.assertEqual(self.run_main(), 4)
        self.assertEqual(self.origin_branch(), pushed)

    def test_f12_l2_done_rebase_writes_no_receipt(self):
        self.bodies = [L2D]
        self.advance_main()
        with mock.patch.object(lane1_rebase, "move_local_ref",
                               side_effect=RuntimeError("crash")):
            with self.assertRaises(RuntimeError):
                self.run_main()
        self.assertIsNone(lane1_rebase.read_receipt(str(self.repo), ISSUE))

    def test_f13_same_pass_unrelated_old_writes_fresh_receipt(self):
        # Carry-forward guard: the prior receipt names this PASS, but `old`
        # is not a SHA it says was pushed, so the receipt starts fresh.
        lane1_rebase.receipt_path(str(self.repo), ISSUE).write_text(json.dumps(
            {"issue": ISSUE, "passed_sha": self.branch_sha,
             "rebased_shas": ["0123456789abcdef0123456789abcdef01234567"]}))
        self.bodies = [L2D, gate("PASS", self.branch_sha)]
        self.advance_main()
        with mock.patch.object(lane1_rebase, "move_local_ref",
                               side_effect=RuntimeError("crash")):
            with self.assertRaises(RuntimeError):
                self.run_main()
        receipt = lane1_rebase.read_receipt(str(self.repo), ISSUE)
        self.assertEqual(receipt["rebased_shas"], [self.origin_branch()])


SPEC = "## Lane 3 Test Spec\n\n**Cases:** 3\n\n<!-- l1-post v1; kind=spec; posted-by=LANE3 -->"


def l1(kind):
    return f"## x\n\n<!-- l1-post v1; kind={kind}; sha=a; body-sha256=b -->"


def retest(gate_id, sha, *, digest=True, edited=False):
    """An `l1_post.py --kind retest` body (harmonic-forge#1694): footer
    `kind=retest; sha=; gate-result=;` and a body-sha256 over the text above."""
    import hashlib
    prefix = ("## Retest\n\n**Finding:** TC3's expectation was wrong\n"
              "**Ruling:** Retest (operator)\n**Next:** Lane 3 re-tests")
    field = f" body-sha256={hashlib.sha256(prefix.encode()).hexdigest()};" if digest else ""
    body = (f"{prefix}\n\n<!-- l1-post v1; kind=retest; sha={sha}; gate-result={gate_id};"
            f"{field} checks=body-validation -->")
    return body.replace("TC3's", "TC4's") if edited else body


def discussion(poster):
    """A `post_lane_discussion` comment from `poster` (harmonic-forge#1694 E)."""
    return f"## Note\n\nA remark.\n\n<!-- l1-post v1; kind=discussion; posted-by={poster} -->"


def decoy_retest(sha, gate_id):
    """harmonic-forge#1694 mechanism C (mirrors `test_check_lane3_ready`'s): a
    retest with its own digest-valid footer, then an indented
    `kind=discussion` decoy footer whose digest covers everything above it."""
    import hashlib
    prefix = "## Retest\n\n**Finding:** TC3\n**Ruling:** Retest\n**Next:** re-test"
    own = (f"<!-- l1-post v1; kind=retest; sha={sha}; gate-result={gate_id}; "
           f"body-sha256={hashlib.sha256(prefix.encode()).hexdigest()} -->")
    head = f"{prefix}\n\n{own}\n\n    "
    decoy_digest = hashlib.sha256(head.rstrip("\n").encode()).hexdigest()
    return f"{head}<!-- l1-post v1; kind=discussion; body-sha256={decoy_digest} -->"


#: A Lane 1 rework whose own footer the belt classifier reads (no digest).
REWORK_V = "## Rework\n\n**Finding:** x\n\n<!-- l1-post v1; kind=rework; sha=a -->"


class SpecAndRetestAdmissionTests(_Fixture):
    """harmonic-forge#1694 AC1, AC3, AC4: `l3.spec` and `l1.retest` are
    admitted like `l2.done`; every other check still runs after them."""

    def setUp(self):
        super().setUp()
        self.marker.stop()
        self.comments = []
        thread = lane1_rebase._thread()
        for patcher in (mock.patch.object(thread, "comments",
                                          side_effect=lambda *a: list(self.comments)),
                        mock.patch.object(lane1_rebase, "repo_slug", return_value="o/r")):
            patcher.start()
            self.addCleanup(patcher.stop)

    AT = "2026-11-30T00:00:00Z"

    def thread(self, *bodies, edited=()):
        """Comments 100, 101, ...; an index in `edited` has `updated_at` after
        its `created_at` (GitHub's own record of an edit)."""
        self.comments = [{"id": 100 + n, "body": b, "created_at": self.AT,
                          "updated_at": "2026-11-30T01:00:00Z" if n in edited else self.AT}
                         for n, b in enumerate(bodies)]

    def marker_of(self, *bodies, edited=()):
        self.thread(*bodies, edited=edited)
        return lane1_rebase.newest_lane_marker("/x", ISSUE)

    def run_captured(self):
        out = io.StringIO()
        with contextlib.redirect_stdout(out), contextlib.redirect_stderr(io.StringIO()):
            code = self.run_main()
        return code, out.getvalue()

    def open_gate_on_old_sha(self):
        gate_dir = self.tmp / "gate"
        sh(self.repo, "worktree", "add", "-q", "--detach", str(gate_dir), self.branch_sha)
        Path(sh(gate_dir, "rev-parse", "--absolute-git-dir"), "LANE3_ACTIVE").touch()

    # AC1 ------------------------------------------------------------------
    def test_l3_spec_marker_rebases_and_prints_new(self):
        # Kill check 1: restoring `elif marker != "l2.done":` exits 4 here.
        with mock.patch.object(lane1_rebase, "newest_lane_marker", return_value="l3.spec"):
            self.advance_main()
            code, out = self.run_captured()
        self.assertEqual(code, 0)
        self.assertIn(f"new={self.origin_branch()}", out)
        self.assertNotEqual(self.origin_branch(), self.branch_sha)
        self.assertIsNone(lane1_rebase.read_receipt(str(self.repo), ISSUE))

    def test_spec_then_lane1_ae_and_sweep_reads_l3_spec(self):
        # hrse#2933 / hrse#2950's shape: Lane 1's AE, sweep and ready-for-l3
        # leave the spec the newest marker.
        self.assertEqual(self.marker_of(L2D, SPEC, l1("ae"), l1("sweep"), l1("ready-for-l3")),
                         "l3.spec")
        self.advance_main()
        self.assertEqual(self.run_captured()[0], 0)

    def test_l3_spec_tooling_exception_exits_4(self):
        self.thread(L2D, SPEC)
        self.advance_main()
        with mock.patch.object(lane1_rebase, "issue_labels", return_value={"tooling-exception"}):
            self.assertEqual(self.run_captured()[0], 4)
        self.assertEqual(self.origin_branch(), self.branch_sha)

    # AC3 ------------------------------------------------------------------
    def test_retest_naming_the_newest_fail_rebases(self):
        self.thread(L2D, gate("FAIL", self.branch_sha), retest(101, self.branch_sha))
        self.assertEqual(lane1_rebase.newest_lane_marker("/x", ISSUE), "l1.retest")
        self.advance_main()
        code, out = self.run_captured()
        self.assertEqual(code, 0)
        self.assertIn(f"new={self.origin_branch()}", out)
        self.assertIsNone(lane1_rebase.read_receipt(str(self.repo), ISSUE))

    def test_retest_naming_a_blocked_report_is_admitted(self):
        self.assertEqual(self.marker_of(L2D, gate("BLOCKED", self.branch_sha),
                                        retest(101, self.branch_sha)), "l1.retest")

    def test_retest_after_a_lane1_discussion_is_still_admitted(self):
        self.assertEqual(self.marker_of(L2D, gate("FAIL", self.branch_sha), l1("discussion"),
                                        retest(101, self.branch_sha)), "l1.retest")

    def test_retest_naming_no_unruled_report_does_not_clear(self):
        # Kill check 2 (epoch-1 PATCH): the retest names 999, which is no
        # unruled report; dropping the `gate-result=` id match clears 101.
        self.assertEqual(self.marker_of(L2D, gate("FAIL", self.branch_sha), retest(999, self.branch_sha)),
                         "l3.gate-result")

    def test_retest_naming_an_older_gate_report_exits_4(self):
        # Since the epoch-1 PATCH the retest clears 101 and 102 still blocks.
        self.thread(L2D, gate("FAIL", self.branch_sha), gate("FAIL", self.branch_sha),
                    retest(101, self.branch_sha))
        self.assertEqual(lane1_rebase.newest_lane_marker("/x", ISSUE), "l3.gate-result")
        self.advance_main()
        self.assertEqual(self.run_captured()[0], 4)
        self.assertEqual(self.origin_branch(), self.branch_sha)

    def test_retest_with_no_body_sha256_exits_4(self):
        # Kill check 3: dropping the retest's body-sha256 check admits it. A
        # digestless footer is still the comment's own, so only that check
        # refuses it.
        self.thread(L2D, gate("FAIL", self.branch_sha), retest(101, self.branch_sha, digest=False))
        self.assertEqual(lane1_rebase.newest_lane_marker("/x", ISSUE), "l3.gate-result")
        self.advance_main()
        self.assertEqual(self.run_captured()[0], 4)

    def test_edited_retest_exits_4(self):
        self.assertEqual(self.marker_of(L2D, gate("FAIL", self.branch_sha),
                                        retest(101, self.branch_sha, edited=True)), "l3.gate-result")

    def test_no_retest_after_a_fail_exits_4(self):
        self.assertEqual(self.marker_of(L2D, gate("FAIL", self.branch_sha), l1("ready-for-l3")),
                         "l3.gate-result")

    def test_a_retest_before_the_fail_does_not_admit_it(self):
        self.assertEqual(self.marker_of(L2D, retest(102, self.branch_sha),
                                        gate("FAIL", self.branch_sha)), "l3.gate-result")

    def test_a_later_gate_report_replaces_the_retest(self):
        self.assertEqual(self.marker_of(L2D, gate("FAIL", self.branch_sha), retest(101, self.branch_sha),
                                        gate("FAIL", self.branch_sha)), "l3.gate-result")

    def test_a_later_rework_replaces_the_retest(self):
        self.assertEqual(self.marker_of(L2D, gate("FAIL", self.branch_sha), retest(101, self.branch_sha),
                                        REWORK), "l1.rework")

    def test_a_retest_quoted_in_a_fence_is_not_read(self):
        fenced = "Earlier:\n\n```\n" + retest(101, self.branch_sha) + "\n```\n"
        self.assertEqual(self.marker_of(L2D, gate("FAIL", self.branch_sha), fenced), "l3.gate-result")

    # Mechanism B (operator ruling D108) -----------------------------------
    def test_a_retest_github_shows_edited_exits_4(self):
        """Footer fields sit outside the digest, so an edit that re-points
        `gate-result=` keeps it; GitHub's `updated_at` does not. Dropping the
        check returns `l1.retest`."""
        self.thread(L2D, gate("FAIL", self.branch_sha), retest(101, self.branch_sha), edited=(2,))
        self.assertEqual(lane1_rebase.newest_lane_marker("/x", ISSUE), "l3.gate-result")
        self.advance_main()
        self.assertEqual(self.run_captured()[0], 4)

    def test_a_retest_naming_an_edited_gate_report_exits_4(self):
        self.thread(L2D, gate("FAIL", self.branch_sha), retest(101, self.branch_sha), edited=(1,))
        self.assertEqual(lane1_rebase.newest_lane_marker("/x", ISSUE), "l3.gate-result")

    def test_a_retest_with_no_readable_timestamps_is_not_admitted(self):
        self.thread(L2D, gate("FAIL", self.branch_sha), retest(101, self.branch_sha))
        del self.comments[2]["updated_at"]
        self.assertEqual(lane1_rebase.newest_lane_marker("/x", ISSUE), "l3.gate-result")

    # Mechanism C ---------------------------------------------------------
    def test_a_retest_with_a_trailing_decoy_footer_is_admitted_as_a_retest(self):
        """The admission side of mechanism C: the belt's classifier reads the
        retest's own footer past an indented decoy, so `check_lane3_ready`'s
        AC6 guard must read it the same way (its decoy test)."""
        self.assertEqual(self.marker_of(L2D, gate("FAIL", self.branch_sha),
                                        decoy_retest(self.branch_sha, 101)), "l1.retest")

    # Mechanism D (operator ruling D107) -----------------------------------
    def test_a_spec_after_an_unruled_fail_exits_4(self):
        """FAIL, then a Lane 3 spec, no retest: the unruled FAIL governs
        (AC3/AC4). Without the `unruled` tracking the spec reads `l3.spec`."""
        self.thread(L2D, gate("FAIL", self.branch_sha), SPEC)
        self.assertEqual(lane1_rebase.newest_lane_marker("/x", ISSUE), "l3.gate-result")
        self.advance_main()
        self.assertEqual(self.run_captured()[0], 4)
        self.assertEqual(self.origin_branch(), self.branch_sha)

    def test_a_spec_after_an_unruled_fail_names_the_report_and_the_ways_out(self):
        """Pitch-inspection item 2: the newest comment is the spec, so the
        exit-4 message names the unruled report (101) and both ways out; a
        FAIL with no spec after it keeps the generic message."""
        def stderr_of():
            err = io.StringIO()
            with contextlib.redirect_stdout(io.StringIO()), contextlib.redirect_stderr(err):
                self.assertEqual(self.run_main(), 4)
            return err.getvalue()
        self.advance_main()
        self.thread(L2D, gate("FAIL", self.branch_sha), SPEC)
        err = stderr_of()
        self.assertIn("gate report 101 is a non-PASS (or edited) verdict no ruling has answered", err)
        self.assertIn("--kind retest --gate-result 101", err)
        self.assertIn("rework", err)

    def test_an_unretestable_report_names_rework_as_the_only_way_out(self):
        """F1694 reforge (AC3): an edited FAIL cannot be retested, so the
        exit-4 message offers only a rework or a later Lane 2 completion."""
        self.advance_main()
        self.thread(L2D, gate("FAIL", self.branch_sha), SPEC, edited=(1,))
        err = io.StringIO()
        with contextlib.redirect_stdout(io.StringIO()), contextlib.redirect_stderr(err):
            self.assertEqual(self.run_main(), 4)
        self.assertIn("gate report 101", err.getvalue())
        self.assertIn("It cannot be retested", err.getvalue())
        self.assertNotIn("--kind retest", err.getvalue())

    def test_a_spec_after_a_ruled_fail_is_admitted(self):
        """D's control: FAIL, retest naming it, then a spec."""
        self.thread(L2D, gate("FAIL", self.branch_sha), retest(101, self.branch_sha), SPEC)
        self.assertEqual(lane1_rebase.newest_lane_marker("/x", ISSUE), "l3.spec")
        self.advance_main()
        self.assertEqual(self.run_captured()[0], 0)

    def test_a_retest_after_the_spec_still_rules_the_fail(self):
        self.assertEqual(self.marker_of(L2D, gate("FAIL", self.branch_sha), SPEC,
                                        retest(101, self.branch_sha)), "l1.retest")

    def test_a_spec_after_a_rework_alone_is_admitted(self):
        """Pass-2 finding K, split: a granting Lane 1 rework clears the
        unruled report on its own. A clear that honors only `l2.done` exits 4."""
        self.assertEqual(self.marker_of(L2D, gate("FAIL", self.branch_sha), REWORK_V, SPEC),
                         "l3.spec")

    def test_a_spec_after_an_l2d_alone_is_admitted(self):
        """Pass-2 finding K, split: a granting Lane 2 completion clears the
        unruled report on its own. A clear that honors only a rework exits 4."""
        self.assertEqual(self.marker_of(L2D, gate("FAIL", self.branch_sha), L2D, SPEC),
                         "l3.spec")

    def test_an_edited_rework_does_not_clear(self):
        """A clear reads `grants`: GitHub shows the rework edited."""
        self.assertEqual(self.marker_of(L2D, gate("FAIL", self.branch_sha), REWORK_V, SPEC,
                                        edited=(2,)), "l3.gate-result")

    def test_a_legacy_l2d_heading_does_not_clear(self):
        """A markerless `## L2D` heading never grants, so it leaves the
        report unruled (fail-closed)."""
        self.assertEqual(self.marker_of(L2D, gate("FAIL", self.branch_sha), "## L2D\n\nDone."),
                         "l3.gate-result")

    # F1694 reforge (D146): a block reads `may_be` ----------------------------
    def test_an_edited_fail_then_a_spec_exits_4(self):
        """Pass-2 finding I-1: the edited FAIL is no longer invisible."""
        self.thread(L2D, gate("FAIL", self.branch_sha), SPEC, edited=(1,))
        self.assertEqual(lane1_rebase.newest_lane_marker("/x", ISSUE), "l3.gate-result")
        self.advance_main()
        self.assertEqual(self.run_captured()[0], 4)
        self.assertEqual(self.origin_branch(), self.branch_sha)

    def test_a_fail_whose_digest_breaks_then_a_spec_exits_4(self):
        body = gate("FAIL", self.branch_sha,
                    footer="kind=gate-result; posted-by=LANE3; body-sha256=" + "0" * 64)
        self.assertEqual(self.marker_of(L2D, body, SPEC), "l3.gate-result")

    def test_a_markerless_fail_then_a_spec_exits_4(self):
        body = f"## Lane 3 Gate Results — FAIL\n\nHead-SHA: `{self.branch_sha}`\n"
        self.assertEqual(self.marker_of(L2D, body, SPEC), "l3.gate-result")

    def test_a_discussion_footer_fail_after_l2d_exits_4(self):
        """Pass-2 finding I-2: the lane-comment default footer. Base 3ae58703
        exited 4 here; the discussion skip admitted it as `l2.done`."""
        self.thread(L2D, gate("FAIL", self.branch_sha, footer="kind=discussion; posted-by=LANE3"))
        self.assertEqual(lane1_rebase.newest_lane_marker("/x", ISSUE), "l3.gate-result")
        self.advance_main()
        self.assertEqual(self.run_captured()[0], 4)

    def test_a_discussion_footer_fail_then_a_spec_exits_4(self):
        self.assertEqual(self.marker_of(
            L2D, gate("FAIL", self.branch_sha, footer="kind=discussion; posted-by=LANE3"), SPEC),
            "l3.gate-result")

    def test_a_retest_naming_a_discussion_footer_fail_is_admitted(self):
        """D147: the named report grants as a gate report."""
        self.assertEqual(self.marker_of(
            L2D, gate("FAIL", self.branch_sha, footer="kind=discussion; posted-by=LANE3"),
            retest(101, self.branch_sha)), "l1.retest")

    def test_a_digestless_discussion_footer_pass_after_l2d_is_admitted(self):
        """Pitch change 2, then the cluster PATCH: D147's lane-comment PASS
        grants, so L2D, PASS reads as that PASS and stays rebaseable."""
        self.assertEqual(self.marker_of(
            L2D, gate("PASS", self.branch_sha, footer="kind=discussion; posted-by=LANE3")),
            f"l3.pass:{self.branch_sha}")

    def test_an_edited_gate_result_pass_does_not_clear_a_fail(self):
        """Reforge pass 1, P (B1): an edited `kind=gate-result` PASS after a
        FAIL, then a spec, exits 4. The allowlist read alone cleared it."""
        self.thread(L2D, gate("FAIL", self.branch_sha), gate("PASS", self.branch_sha), SPEC,
                    edited=(2,))
        self.assertEqual(lane1_rebase.newest_lane_marker("/x", ISSUE), "l3.gate-result")
        self.advance_main()
        self.assertEqual(self.run_captured()[0], 4)
        self.assertEqual(self.origin_branch(), self.branch_sha)

    def test_a_fail_edited_into_a_pass_is_not_a_pass(self):
        marker = self.marker_of(L2D, gate("PASS", self.branch_sha), edited=(1,))
        self.assertEqual(marker, "l3.gate-result")

    def test_a_discussion_footer_pass_after_a_fail_clears_it(self):
        """Reforge pass 1, P (B2): D147's shape grants, so its PASS clears the
        FAIL and the PASS path admits the rebase at the head."""
        self.thread(L2D, gate("FAIL", self.branch_sha),
                    gate("PASS", self.branch_sha, footer="kind=discussion; posted-by=LANE3"))
        self.assertEqual(lane1_rebase.newest_lane_marker("/x", ISSUE),
                         f"l3.pass:{self.branch_sha}")
        self.advance_main()
        self.assertEqual(self.run_captured()[0], 0)

    def test_a_footerless_pass_then_a_spec_exits_4(self):
        """A PASS with no footer does not grant, so it is a possible gate
        report that blocks; a spec after it does not admit. Skipping a
        non-granting PASS instead admits `l3.spec`."""
        footerless = gate("PASS", self.branch_sha).rsplit("\n\n<!--", 1)[0]
        self.assertEqual(self.marker_of(L2D, footerless, SPEC), "l3.gate-result")

    def test_an_edited_spec_does_not_admit(self):
        """Reforge pass 1, S: `l3.spec` is set only by a granting spec."""
        self.assertEqual(self.marker_of(L2D, SPEC, edited=(1,)), "l2.done")

    def test_an_edited_pass_of_another_shape_blocks(self):
        self.assertEqual(self.marker_of(
            L2D, gate("PASS", self.branch_sha, footer="kind=discussion; posted-by=LANE3"),
            edited=(1,)), "l3.gate-result")

    def test_a_lane1_discussion_with_a_visible_gate_heading_blocks(self):
        """Amended AC1 (epoch-1 sticky-wicket PATCH): a visible gate heading
        is a possible gate report whatever its poster; a Lane 1 discussion
        is not a granting kind, so precedence does not exempt it."""
        visible = ("## Note\n\n## Lane 3 Gate Results — FAIL\n\n"
                   "<!-- l1-post v1; kind=discussion -->")
        self.assertEqual(self.marker_of(L2D, visible), "l3.gate-result")

    def test_a_lane1_discussion_quoting_a_gate_heading_does_not_block(self):
        """A `>`-quoted heading is evidence, not a report (visible text only)."""
        quoted = ("## Note\n\n> ## Lane 3 Gate Results — FAIL\n\n"
                  "<!-- l1-post v1; kind=discussion -->")
        self.assertEqual(self.marker_of(L2D, quoted), "l2.done")

    def test_a_spec_after_a_pass_is_admitted(self):
        self.assertEqual(self.marker_of(L2D, gate("FAIL", self.branch_sha),
                                        gate("PASS", self.branch_sha), SPEC), "l3.spec")

    # Epoch-1 sticky-wicket PATCH (issuecomment-7370347246) -------------------
    def test_an_l3f_token_with_a_lane3_discussion_footer_then_a_spec_exits_4(self):
        """Survivor R: a `## L3F` token report is a possible gate report
        (`gate_ci.GATE_TOKEN` on visible text), footer or not."""
        token = "## L3F\n\nTC2 failed.\n\n<!-- l1-post v1; kind=discussion; posted-by=LANE3 -->"
        self.assertEqual(self.marker_of(L2D, token, SPEC), "l3.gate-result")

    def test_a_footerless_l3f_token_then_a_spec_exits_4(self):
        self.assertEqual(self.marker_of(L2D, "## L3F\n\nTC2 failed.\n", SPEC), "l3.gate-result")

    def test_a_granting_l2d_quoting_a_gate_heading_clears(self):
        """Precedence: a comment whose own marker grants as another kind is
        read as that kind. Dropping precedence blocks on the L2D."""
        l2d = ("## L2D\n\nFixed what `## Lane 3 Gate Results — FAIL` found.\n\n"
               "## Lane 3 Gate Results — FAIL\n\n"
               "<!-- l1-post v1; kind=completion; posted-by=LANE2 -->")
        self.assertEqual(self.marker_of(L2D, gate("FAIL", self.branch_sha), l2d, SPEC), "l3.spec")

    def test_a_granting_rework_quoting_a_gate_heading_clears(self):
        rework = ("## Rework\n\n## Lane 3 Gate Results — FAIL\n\n**Finding:** x\n\n"
                  "<!-- l1-post v1; kind=rework; sha=a -->")
        self.assertEqual(self.marker_of(L2D, gate("FAIL", self.branch_sha), rework, SPEC),
                         "l3.spec")

    def test_a_retest_clears_only_the_report_it_names(self):
        """Survivor U: FAIL A (101), FAIL B (102), a retest naming 102, then a
        spec: A is still unruled. One slot let B overwrite A."""
        self.thread(L2D, gate("FAIL", self.branch_sha), gate("FAIL", self.branch_sha),
                    retest(102, self.branch_sha), SPEC, edited=(1,))
        hidden = []
        self.assertEqual(lane1_rebase.newest_lane_marker("/x", ISSUE, hidden), "l3.gate-result")
        self.assertEqual([c["id"] for c in hidden], [101])

    def test_the_exit_4_message_names_every_unanswered_report(self):
        self.advance_main()
        self.thread(L2D, gate("FAIL", self.branch_sha), gate("FAIL", self.branch_sha), SPEC,
                    edited=(1, 2))
        err = io.StringIO()
        with contextlib.redirect_stdout(io.StringIO()), contextlib.redirect_stderr(err):
            self.assertEqual(self.run_main(), 4)
        self.assertIn("gate report 101", err.getvalue())
        self.assertIn("(also unanswered: 102)", err.getvalue())

    def test_a_retest_is_offered_only_for_the_newest_report(self):
        """Post-verdict finding 2: FAIL 101, FAIL 102, a retest of 102, a
        spec. 101 is the one unruled report, but the validator refuses a
        retest of anything but the newest report (102), so the message
        offers only a rework or a Lane 2 completion. Offering
        `--gate-result 101` here is the bug."""
        self.advance_main()
        self.thread(L2D, gate("FAIL", self.branch_sha), gate("FAIL", self.branch_sha),
                    retest(102, self.branch_sha), SPEC)
        err = io.StringIO()
        with contextlib.redirect_stdout(io.StringIO()), contextlib.redirect_stderr(err):
            self.assertEqual(self.run_main(), 4)
        self.assertIn("gate report 101", err.getvalue())
        self.assertIn("only the issue's newest gate report can be retested", err.getvalue())
        self.assertNotIn("--kind retest", err.getvalue())

    def test_two_unruled_reports_offer_no_retest(self):
        self.advance_main()
        self.thread(L2D, gate("FAIL", self.branch_sha), gate("FAIL", self.branch_sha), SPEC)
        err = io.StringIO()
        with contextlib.redirect_stdout(io.StringIO()), contextlib.redirect_stderr(err):
            self.assertEqual(self.run_main(), 4)
        self.assertIn("(also unanswered: 102)", err.getvalue())
        self.assertNotIn("--kind retest", err.getvalue())

    def test_a_retest_naming_a_lane_unset_fail_does_not_clear(self):
        """Survivor G: a report with no `posted-by` blocks but does not grant,
        so a retest naming it rules nothing."""
        self.assertEqual(self.marker_of(L2D, gate("FAIL", self.branch_sha, footer="kind=gate-result"),
                                        retest(101, self.branch_sha)), "l3.gate-result")

    def test_an_l3p_token_discussion_after_a_fail_then_a_spec_exits_4(self):
        """Survivor H: a `## L3P` discussion is a possible gate report that
        is not an allowlisted PASS, so it does not clear the FAIL."""
        l3p = "## L3P\n\nAll green.\n\n<!-- l1-post v1; kind=discussion; posted-by=LANE3 -->"
        self.assertEqual(self.marker_of(L2D, gate("FAIL", self.branch_sha), l3p, SPEC),
                         "l3.gate-result")

    # Mechanism E ---------------------------------------------------------
    def test_a_lane3_discussion_after_a_retest_is_no_transition(self):
        """Removing the discussion skip gives `l3.discussion`."""
        self.assertEqual(self.marker_of(L2D, gate("FAIL", self.branch_sha),
                                        retest(101, self.branch_sha), discussion("LANE3")),
                         "l1.retest")

    def test_a_lane2_discussion_after_a_retest_is_no_transition(self):
        self.assertEqual(self.marker_of(L2D, gate("FAIL", self.branch_sha),
                                        retest(101, self.branch_sha), discussion("LANE2")),
                         "l1.retest")

    def test_a_lane3_discussion_after_l2d_is_no_transition(self):
        """The noted side effect: matches the belt (`KIND_OWNER` None)."""
        self.assertEqual(self.marker_of(L2D, discussion("LANE3")), "l2.done")

    # AC4 ------------------------------------------------------------------
    def test_open_gate_on_old_sha_with_l3_spec_exits_4(self):
        # Kill check 4: deleting the `lane3_open_on` call, or moving it under
        # the `l2.done` branch, rebases here.
        self.thread(L2D, SPEC, l1("ae"), l1("sweep"))
        self.advance_main()
        self.open_gate_on_old_sha()
        self.assertEqual(self.run_captured()[0], 4)
        self.assertEqual(self.origin_branch(), self.branch_sha)

    def test_open_gate_on_old_sha_with_l1_retest_exits_4(self):
        self.thread(L2D, gate("FAIL", self.branch_sha), retest(101, self.branch_sha))
        self.advance_main()
        self.open_gate_on_old_sha()
        self.assertEqual(self.run_captured()[0], 4)
        self.assertEqual(self.origin_branch(), self.branch_sha)


PKG = "frontend/package.json"


def pkg(version):
    return f'{{\n  "name": "app",\n  "version": "{version}",\n  "type": "module"\n}}\n'


class _ConflictFixture(_Fixture):
    """A branch and a main that can each change any file. No tests of its own:
    test_baseline_render.py borrows its helpers."""

    def setUp(self):
        super().setUp()
        # Put package.json on main, then rebuild the branch on top of it.
        sh(self.other, "checkout", "-q", "main")
        sh(self.other, "pull", "-q", "origin", "main")
        self.write(self.other, {PKG: pkg("2.9.40")}, "add package.json")
        sh(self.other, "push", "-q", "origin", "main")
        sh(self.impl, "fetch", "-q", "origin")
        sh(self.impl, "reset", "-q", "--hard", "origin/main")
        sh(self.impl, "push", "-q", "-f", "origin", f"HEAD:{BRANCH}")

    def write(self, cwd, files, msg):
        for name, content in files.items():
            path = Path(cwd, name)
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_text(content)
            sh(cwd, "add", name)
        sh(cwd, "commit", "-q", "-m", msg)
        return sh(cwd, "rev-parse", "HEAD")

    def on_branch(self, files, msg):
        sha = self.write(self.impl, files, msg)
        sh(self.impl, "push", "-q", "origin", f"HEAD:{BRANCH}")
        self.branch_sha = sha
        return sha

    def on_main(self, files):
        sh(self.other, "pull", "-q", "origin", "main")
        self.write(self.other, files, "main moves")
        sh(self.other, "push", "-q", "origin", "main")

    def run_captured(self):
        out, err = io.StringIO(), io.StringIO()
        with contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
            code = self.run_main()
        return code, out.getvalue(), err.getvalue()

    def assert_refused(self, code, err):
        self.assertEqual(code, 2, err)
        self.assertEqual(self.origin_branch(), self.branch_sha)
        self.assertEqual(self.local_branch(), self.branch_sha)
        self.assertFalse(self.prep_left())

class VersionConflictTests(_ConflictFixture):
    """harmonic-forge#2261: a version-line conflict stops like any other."""

    def assert_stops_on(self, path):
        code, out, err = self.run_captured()
        self.assert_refused(code, err)
        self.assertIn(f"  {path}\n", err)
        self.assertEqual(out, "")

    def test_a_package_json_version_conflict_stops(self):
        self.on_branch({"code.py": "x = 1\n", PKG: pkg("2.9.41")}, "feature + bump")
        self.on_main({"main.txt": "m\n", PKG: pkg("2.9.42")})
        self.assert_stops_on(PKG)

    def test_a_package_lock_version_conflict_stops(self):
        # A real lock's shape, and a package.json edit that does not conflict: a
        # tool that still resolved lock versions would push here.
        lock = "frontend/package-lock.json"

        def body(version):
            return json.dumps({"name": "app", "version": version, "lockfileVersion": 3,
                               "packages": {"": {"name": "app", "version": version}}}, indent=2) + "\n"

        self.on_main({lock: body("2.9.40")})
        sh(self.impl, "fetch", "-q", "origin")
        sh(self.impl, "reset", "-q", "--hard", "origin/main")
        self.on_branch({lock: body("2.9.41"),
                        PKG: pkg("2.9.40").replace('"module"', '"commonjs"')}, "bump")
        self.on_main({lock: body("2.9.42")})
        self.assert_stops_on(lock)

    def test_a_failed_rebase_that_reports_no_path_stops(self):
        self.on_branch({"code.py": "x = 1\n"}, "feature")
        self.on_main({"main.txt": "m\n"})
        real_git = lane1_rebase.git

        def failing_rebase(cwd, *args, **kwargs):
            if args[:3] == lane1_rebase._REBASE and args[3:] != ("--continue",):
                return subprocess.CompletedProcess(args, 1, "", "could not start")
            return real_git(cwd, *args, **kwargs)

        with mock.patch.object(lane1_rebase, "git", side_effect=failing_rebase):
            self.assert_stops_on("(none reported)")

    def test_a_branch_with_no_shared_history_stops(self):
        sh(self.impl, "checkout", "-q", "--orphan", "unrelated")
        sha = self.write(self.impl, {"alone.txt": "a\n"}, "unrelated history")
        sh(self.impl, "checkout", "-q", "-B", BRANCH, sha)
        sh(self.impl, "push", "-q", "-f", "origin", f"HEAD:{BRANCH}")
        code, _out, err = self.run_captured()
        self.assertEqual(code, 1, err)
        self.assertIn("merge-base", err)
        self.assertEqual(self.origin_branch(), sha)
        self.assertEqual(self.local_branch(), sha)
        self.assertFalse(self.prep_left())


def _generate(prep):
    """The stub regeneration: gen.txt lists every src*.txt, so the right answer
    depends on both sides and taking either side alone is detectably wrong."""
    srcs = sorted(p.name for p in Path(prep).glob("src*.txt"))
    Path(prep, "gen.txt").write_text("".join(f"{n}\n" for n in srcs))


class RegenerateTests(_ConflictFixture):
    """harmonic-forge#1057: declared generated files take main's side during
    the rebase and are regenerated once after it."""

    def setUp(self):
        super().setUp()
        self.calls = []
        self.declared = {"gen.txt": "gen"}
        self.fail_task = None
        self.stray = False
        cfg = mock.patch.object(lane1_rebase, "regenerate_config",
                                side_effect=lambda _r: (dict(self.declared), "prov"))
        task = mock.patch.object(lane1_rebase, "run_task", side_effect=self._task)
        cfg.start()
        task.start()
        self.addCleanup(cfg.stop)
        self.addCleanup(task.stop)

    def _task(self, prep, name):
        self.calls.append(name)
        if name == self.fail_task:
            return subprocess.CompletedProcess([], 1, "", "boom")
        if name == "const":
            return subprocess.CompletedProcess([], 0, "", "")
        if name == "both":
            # One task writes two declared pages (harmonic-forge#1950 reforge pass 2 #4).
            _generate(prep)
            Path(prep, "count.txt").write_text(f"{len(list(Path(prep).glob('src*.txt')))}\n")
        if name == "drop":
            # Regenerates gen.txt and deletes the declared count.txt (post-verdict read).
            _generate(prep)
            Path(prep, "count.txt").unlink(missing_ok=True)
        if name == "gen":
            _generate(prep)
            if self.stray:
                Path(prep, "README.md").write_text("rewritten\n")
        return subprocess.CompletedProcess([], 0, "", "")

    def gen_on_origin(self):
        return sh(self.origin, "show", f"refs/heads/{BRANCH}:gen.txt")

    def test_r1_generated_only_conflict_regenerates_and_pushes(self):
        self.on_branch({"src1.txt": "a\n", "gen.txt": "src1.txt\n"}, "feature")
        self.on_main({"src2.txt": "b\n", "gen.txt": "src2.txt\n"})
        code, out, err = self.run_captured()
        self.assertEqual(code, 0, err)
        self.assertEqual(self.gen_on_origin(), "src1.txt\nsrc2.txt")
        self.assertEqual(self.calls, ["prov", "gen"])
        self.assertIn("regenerated=gen.txt", out)
        self.assertEqual(self.local_branch(), self.origin_branch())

    def test_r2_regeneration_failure_exits_2_nothing_pushed(self):
        self.fail_task = "gen"
        self.on_branch({"src1.txt": "a\n", "gen.txt": "src1.txt\n"}, "feature")
        self.on_main({"src2.txt": "b\n", "gen.txt": "src2.txt\n"})
        code, _, err = self.run_captured()
        self.assert_refused(code, err)
        self.assertIn("boom", err)

    def test_r3_provision_failure_exits_2(self):
        self.fail_task = "prov"
        self.on_branch({"src1.txt": "a\n", "gen.txt": "src1.txt\n"}, "feature")
        self.on_main({"src2.txt": "b\n", "gen.txt": "src2.txt\n"})
        self.assert_refused(*self.run_captured()[::2])
        self.assertEqual(self.calls, ["prov"])

    def test_r4_change_outside_declared_paths_exits_2(self):
        self.stray = True
        self.on_branch({"src1.txt": "a\n", "gen.txt": "src1.txt\n"}, "feature")
        self.on_main({"src2.txt": "b\n", "gen.txt": "src2.txt\n"})
        code, _, err = self.run_captured()
        self.assert_refused(code, err)
        self.assertIn("README.md", err)

    def test_r5_undeclared_conflict_alongside_exits_2(self):
        self.on_branch({"gen.txt": "src1.txt\n", "feature.txt": "branch\n"}, "feature")
        self.on_main({"gen.txt": "src2.txt\n", "feature.txt": "main\n"})
        self.assert_refused(*self.run_captured()[::2])
        self.assertEqual(self.calls, [])

    def test_r6_undeclared_generated_file_exits_2(self):
        self.declared = {"other.txt": "gen"}
        self.on_branch({"gen.txt": "src1.txt\n"}, "feature")
        self.on_main({"gen.txt": "src2.txt\n"})
        self.assert_refused(*self.run_captured()[::2])

    def test_r7_delete_modify_on_declared_file_exits_2(self):
        self.on_main({"gen.txt": "v1\n"})
        sh(self.impl, "fetch", "-q", "origin")
        sh(self.impl, "reset", "-q", "--hard", "origin/main")
        self.on_branch({"gen.txt": "v2\n"}, "branch edits gen")
        sh(self.other, "pull", "-q", "origin", "main")
        sh(self.other, "rm", "-q", "gen.txt")
        sh(self.other, "commit", "-q", "-m", "main deletes gen")
        sh(self.other, "push", "-q", "origin", "main")
        code, _, err = self.run_captured()
        self.assert_refused(code, err)
        self.assertIn("delete/modify", err)

    def test_r8_conflicts_at_two_stops_regenerate_once(self):
        self.on_branch({"src1.txt": "a\n", "gen.txt": "src1.txt\n"}, "first")
        self.on_branch({"src3.txt": "c\n", "gen.txt": "src1.txt\nsrc3.txt\n"}, "second")
        self.on_main({"src2.txt": "b\n", "gen.txt": "src2.txt\n"})
        code, _, err = self.run_captured()
        self.assertEqual(code, 0, err)
        self.assertEqual(self.gen_on_origin(), "src1.txt\nsrc2.txt\nsrc3.txt")
        self.assertEqual(self.calls.count("gen"), 1)
        # AC2 (pass 2): exactly one added regeneration commit, declared paths only.
        commits = sh(self.origin, "log", "--format=%s", f"main..refs/heads/{BRANCH}").splitlines()
        self.assertEqual(commits, ["regenerate gen.txt after rebase onto origin/main (lane1-rebase)",
                                   "second", "first"])
        self.assertEqual(sh(self.origin, "show", "--name-only", "--format=",
                            f"refs/heads/{BRANCH}"), "gen.txt")

    def test_r9_version_and_generated_conflict_at_one_stop_exits_2(self):
        self.on_branch({"src1.txt": "a\n", "gen.txt": "src1.txt\n", PKG: pkg("2.9.41")},
                       "feature + bump")
        self.on_main({"src2.txt": "b\n", "gen.txt": "src2.txt\n", PKG: pkg("2.9.42")})
        code, _, err = self.run_captured()
        self.assert_refused(code, err)
        self.assertIn(PKG, err)
        self.assertEqual(self.calls, [])

    def test_r18_a_later_undeclared_conflict_exits_2_and_runs_no_task(self):
        """Commit one conflicts only in a declared file, commit two only outside."""
        self.on_branch({"gen.txt": "src1.txt\n"}, "declared")
        self.on_branch({"feature.txt": "branch\n"}, "undeclared")
        self.on_main({"gen.txt": "src2.txt\n", "feature.txt": "main\n"})
        code, _, err = self.run_captured()
        self.assert_refused(code, err)
        self.assertIn("  feature.txt\n", err)
        self.assertNotIn("gen.txt", err)
        self.assertEqual(self.calls, [])

    def test_r11_branch_deletes_declared_file_main_modifies_exits_2(self):
        self.on_main({"gen.txt": "v1\n"})
        sh(self.impl, "fetch", "-q", "origin")
        sh(self.impl, "reset", "-q", "--hard", "origin/main")
        sh(self.impl, "rm", "-q", "gen.txt")
        sh(self.impl, "commit", "-q", "-m", "branch deletes gen")
        sh(self.impl, "push", "-q", "-f", "origin", f"HEAD:{BRANCH}")
        self.branch_sha = sh(self.impl, "rev-parse", "HEAD")
        self.on_main({"gen.txt": "v2\n"})
        code, _, err = self.run_captured()
        self.assert_refused(code, err)
        self.assertIn("delete/modify", err)

    def test_r12_task_that_cannot_launch_exits_2(self):
        self.on_branch({"src1.txt": "a\n", "gen.txt": "src1.txt\n"}, "feature")
        self.on_main({"src2.txt": "b\n", "gen.txt": "src2.txt\n"})
        real_run = subprocess.run

        def no_mise(argv, *args, **kwargs):
            if argv and argv[0] == "mise":
                raise FileNotFoundError("mise")
            return real_run(argv, *args, **kwargs)

        with mock.patch.object(lane1_rebase, "run_task", side_effect=real_run_task):
            with mock.patch.object(lane1_rebase.subprocess, "run", side_effect=no_mise):
                code, _, err = self.run_captured()
        self.assert_refused(code, err)
        self.assertIn("exit 127", err)

    def test_r13_task_with_unmatched_quote_exits_2(self):
        self.declared = {"gen.txt": 'gen "'}
        self.on_branch({"src1.txt": "a\n", "gen.txt": "src1.txt\n"}, "feature")
        self.on_main({"src2.txt": "b\n", "gen.txt": "src2.txt\n"})

        def real_for_gen(prep, task):
            if task == "prov":
                return subprocess.CompletedProcess([], 0, "", "")
            return real_run_task(prep, task)

        with mock.patch.object(lane1_rebase, "run_task", side_effect=real_for_gen):
            code, _, err = self.run_captured()
        self.assert_refused(code, err)
        self.assertIn("exit 127", err)

    def test_r16_a_task_rewriting_an_unconflicted_declared_page_pushes_both(self):
        """harmonic-forge#1950 reforge pass 2 #4: gen.txt conflicts; the same task
        also rewrites count.txt, declared but unconflicted. Both are committed,
        the task runs once, and nothing is refused."""
        self.declared = {"gen.txt": "both", "count.txt": "both"}
        self.on_branch({"src1.txt": "a\n", "gen.txt": "src1.txt\n", "count.txt": "1\n"}, "feature")
        self.on_main({"src2.txt": "b\n", "gen.txt": "src2.txt\n"})
        code, _, err = self.run_captured()
        self.assertEqual(code, 0, err)
        self.assertEqual(self.gen_on_origin(), "src1.txt\nsrc2.txt")
        self.assertEqual(sh(self.origin, "show", f"refs/heads/{BRANCH}:count.txt"), "2")
        self.assertEqual(self.calls, ["prov", "both"])

    def test_r17_a_declared_page_the_task_deletes_is_committed_deleted(self):
        """Post-verdict read: a tracked declared page the task removes is staged
        as a deletion, not left unstaged behind a clean exit."""
        self.declared = {"gen.txt": "drop", "count.txt": "drop"}
        self.on_branch({"src1.txt": "a\n", "gen.txt": "src1.txt\n", "count.txt": "1\n"}, "feature")
        self.on_main({"src2.txt": "b\n", "gen.txt": "src2.txt\n"})
        code, _, err = self.run_captured()
        self.assertEqual(code, 0, err)
        files = sh(self.origin, "ls-tree", "--name-only", f"refs/heads/{BRANCH}").split()
        self.assertNotIn("count.txt", files)
        self.assertEqual(self.gen_on_origin(), "src1.txt\nsrc2.txt")

    def test_r14_noop_regeneration_adds_no_commit(self):
        # AC2 reworded (pass 2): output equal to HEAD needs no commit.
        self.declared = {"gen.txt": "const"}
        self.on_branch({"gen.txt": "branch\n"}, "feature")
        self.on_main({"gen.txt": "main\n"})
        code, out, err = self.run_captured()
        self.assertEqual(code, 0, err)
        self.assertEqual(self.gen_on_origin(), "main")
        self.assertNotIn("regenerate", sh(self.origin, "log", "--format=%s", f"main..refs/heads/{BRANCH}"))

    def test_r15_failed_regeneration_commit_exits_2(self):
        self.on_branch({"src1.txt": "a\n", "gen.txt": "src1.txt\n"}, "feature")
        self.on_main({"src2.txt": "b\n", "gen.txt": "src2.txt\n"})
        real_git = lane1_rebase.git

        def failing_commit(cwd, *args, **kwargs):
            if args[:1] == ("commit",):
                return subprocess.CompletedProcess(args, 1, "", "signing failed")
            return real_git(cwd, *args, **kwargs)

        with mock.patch.object(lane1_rebase, "git", side_effect=failing_commit):
            code, _, err = self.run_captured()
        self.assert_refused(code, err)
        self.assertIn("signing failed", err)

    def test_r10_crash_after_regeneration_push_rerun_exits_3(self):
        self.on_branch({"src1.txt": "a\n", "gen.txt": "src1.txt\n"}, "feature")
        self.on_main({"src2.txt": "b\n", "gen.txt": "src2.txt\n"})
        with mock.patch.object(lane1_rebase, "move_local_ref",
                               side_effect=RuntimeError("crash")):
            with self.assertRaises(RuntimeError):
                self.run_main()
        pushed = self.origin_branch()
        self.assertNotEqual(pushed, self.branch_sha)
        code, _, err = self.run_captured()
        self.assertEqual(code, 3, err)
        self.assertEqual(self.origin_branch(), pushed)


class KeptConflictTests(_ConflictFixture):
    """harmonic-forge#2303: `--keep-conflict`, `--continue` and `--abort`."""

    def setUp(self):
        super().setUp()
        self.checks = []
        self.on_check = lambda prep: 0
        self.declared = {}
        for patcher in (
                mock.patch.object(lane1_rebase, "gate_task", side_effect=lambda _r: self.gate),
                mock.patch.object(lane1_rebase, "regenerate_config",
                                  side_effect=lambda _r: (dict(self.declared), "prov" if self.declared else None)),
                mock.patch.object(lane1_rebase, "run_task", side_effect=self._task)):
            patcher.start()
            self.addCleanup(patcher.stop)
        self.gate = "check"
        self.prep = lane1_rebase.prep_path(str(self.repo), ISSUE)
        self.state = lane1_rebase.state_path(str(self.repo), ISSUE)

    def _task(self, prep, name, timeout=None):
        self.checks.append(name)
        if name == "gen":
            _generate(prep)
        code = self.on_check(prep) if name == "check" else 0
        return subprocess.CompletedProcess([], code, "", "the check says no" if code else "")

    def tool(self, *flag):
        out, err = io.StringIO(), io.StringIO()
        with contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
            code = lane1_rebase.main([*flag, str(self.repo), str(ISSUE), BRANCH])
        return code, out.getvalue(), err.getvalue()

    def conflict(self, name="feature.txt"):
        """One file both sides changed, stopped and kept."""
        self.on_branch({name: "branch\n"}, "branch edits")
        self.on_main({name: "main\n"})
        return self.keep()

    def keep(self):
        code, out, err = self.tool("--keep-conflict")
        self.assertEqual((code, out), (2, ""), err)
        return err

    def resolve(self, name="feature.txt", content="both\n"):
        (self.prep / name).write_text(content)

    def assert_kept(self, code, err, expected=1, says=""):
        """Refused: origin unchanged, the state file and prep worktree still there."""
        self.assertEqual(code, expected, err)
        self.assertIn(says, err)
        self.assertEqual(self.origin_branch(), self.branch_sha)
        self.assertEqual(self.local_branch(), self.branch_sha)
        self.assertTrue(self.state.exists())
        self.assertTrue(self.prep.exists())

    def assert_finished(self, result):
        code, out, err = result
        self.assertEqual(code, 0, err)
        new = self.origin_branch()
        self.assertIn(f"new={new}\n", out)
        self.assertEqual(self.local_branch(), new)
        self.assertEqual(sh(self.impl, "rev-parse", "HEAD"), new)
        self.assertNotEqual(new, self.branch_sha)
        self.assertFalse(self.prep.exists())
        self.assertFalse(self.state.exists())
        return out

    def on_origin(self, name):
        return sh(self.origin, "show", f"refs/heads/{BRANCH}:{name}")

    # ---- the whole path

    def test_a_kept_conflict_is_resolved_checked_and_pushed(self):
        err = self.conflict()
        self.assertIn("  feature.txt\n", err)
        self.assertIn("--continue", err)
        self.assertIn("background", err)
        self.assert_kept(2, err, 2)
        self.resolve()
        out = self.assert_finished(self.tool("--continue"))
        self.assertIn("conflict-resolved=feature.txt\n", out)
        self.assertNotIn("main-moved", out)
        self.assertEqual(self.on_origin("feature.txt"), "both")
        self.assertEqual(self.checks, ["check"])

    def test_two_stops_are_two_exits_2(self):
        self.on_branch({"feature.txt": "one\n"}, "first")
        self.on_branch({"second file.txt": "branch\n"}, "second")
        self.on_main({"feature.txt": "main\n", "second file.txt": "main\n"})
        self.keep()
        self.resolve()
        code, _out, err = self.tool("--continue")
        self.assert_kept(code, err, 2, "  second file.txt\n")
        self.assertNotIn("  feature.txt\n", err)
        self.assertEqual(self.checks, [])
        self.resolve("second file.txt")
        out = self.assert_finished(self.tool("--continue"))
        self.assertIn("conflict-resolved=feature.txt,second file.txt\n", out)

    def test_a_run_that_meets_no_conflict_is_a_plain_run(self):
        self.on_branch({"feature.txt": "branch\n"}, "feature")
        self.on_main({"main.txt": "m\n"})
        code, out, err = self.tool("--keep-conflict")
        self.assertEqual((code, self.checks), (0, []), err)
        self.assertIn(f"new={self.origin_branch()}", out)
        self.assertFalse(self.prep.exists())

    def test_a_plain_run_aborts_and_names_the_kept_form(self):
        self.on_branch({"feature.txt": "branch\n"}, "branch edits")
        self.on_main({"feature.txt": "main\n"})
        code, _out, err = self.run_captured()
        self.assert_refused(code, err)
        self.assertIn(f"--keep-conflict {self.repo} {ISSUE} {BRANCH}", err)
        self.assertFalse(self.state.exists())

    def test_a_recorded_resolution_is_never_reused(self):
        sh(self.repo, "config", "rerere.enabled", "true")
        self.conflict()
        self.assertIn("<<<<<<<", (self.prep / "feature.txt").read_text())
        self.resolve()
        self.assert_finished(self.tool("--continue"))
        cache = Path(sh(self.repo, "rev-parse", "--absolute-git-dir"), "rr-cache")
        self.assertEqual(list(cache.glob("*")) if cache.exists() else [], [])

    # ---- the resolution

    def test_a_leftover_marker_refuses(self):
        self.conflict()
        for body in ("<<<<<<< HEAD\nboth\n", "both\n=======\n", "both\n>>>>>>> x\n"):
            with self.subTest(body=body):
                self.resolve(content=body)
                code, _out, err = self.tool("--continue")
                self.assert_kept(code, err, says="feature.txt: conflict marker on line")
        self.resolve()
        self.assert_finished(self.tool("--continue"))

    def test_marker_text_of_one_sides_own_is_not_a_marker(self):
        own = "Title\n=======\nbranch\n"
        self.on_branch({"feature.txt": own}, "a heading")
        self.on_main({"feature.txt": "main\n"})
        self.keep()
        self.resolve(content=own + "main\n")
        self.assert_finished(self.tool("--continue"))

    def test_a_change_outside_the_conflict_refuses(self):
        self.conflict()
        self.resolve()

        def staged():
            (self.prep / "base.txt").write_text("edited\n")
            sh(self.prep, "add", "base.txt")

        for what, change, name in (
                ("unstaged", lambda: (self.prep / "base.txt").write_text("edited\n"), "base.txt"),
                ("staged", staged, "base.txt"),
                ("new", lambda: (self.prep / "new file.txt").write_text("n\n"), "new file.txt")):
            with self.subTest(what=what):
                change()
                code, _out, err = self.tool("--continue")
                self.assert_kept(code, err, says=f"  {name}\n")
                sh(self.prep, "checkout", "HEAD", "--", "base.txt")
                (self.prep / "new file.txt").unlink(missing_ok=True)
        self.assert_finished(self.tool("--continue"))

    def test_a_delete_modify_conflict_waits_for_a_decision(self):
        for verb, left in (("add", True), ("rm", False)):
            with self.subTest(verb=verb):
                name = f"{verb}.txt"
                self.on_main({name: "v1\n"})
                sh(self.impl, "fetch", "-q", "origin")
                sh(self.impl, "reset", "-q", "--hard", "origin/main")
                sh(self.impl, "push", "-q", "-f", "origin", f"HEAD:{BRANCH}")
                self.on_branch({name: "v2\n"}, "branch edits")
                sh(self.other, "pull", "-q", "origin", "main")
                sh(self.other, "rm", "-q", name)
                sh(self.other, "commit", "-q", "-m", "main deletes")
                sh(self.other, "push", "-q", "origin", "main")
                self.assertIn(f"git add {name}", self.keep())
                code, _out, err = self.tool("--continue")
                self.assert_kept(code, err, says=f"decide with `git add {name}` or `git rm {name}`")
                sh(self.prep, verb, name)
                self.assertEqual(self.tool("--continue")[0], 0)
                names = sh(self.origin, "ls-tree", "--name-only", f"refs/heads/{BRANCH}").split()
                self.assertEqual(name in names, left)

    def test_a_binary_conflict_waits_for_a_decision(self):
        def put(cwd, data):
            Path(cwd, "logo.bin").write_bytes(data)
            sh(cwd, "add", "logo.bin")
            sh(cwd, "commit", "-q", "-m", "logo")

        put(self.impl, b"a\0branch\n")
        sh(self.impl, "push", "-q", "origin", BRANCH)
        self.branch_sha = self.local_branch()
        sh(self.other, "pull", "-q", "origin", "main")
        put(self.other, b"a\0main\n")
        sh(self.other, "push", "-q", "origin", "main")
        self.keep()
        code, _out, err = self.tool("--continue")
        self.assert_kept(code, err, says="git add logo.bin")
        (self.prep / "logo.bin").write_bytes(b"a\0both\n")
        sh(self.prep, "add", "logo.bin")
        self.assert_finished(self.tool("--continue"))

    # ---- the check

    def test_a_failing_check_is_kept_and_run_again(self):
        self.conflict()
        self.resolve()
        self.on_check = lambda prep: 1
        code, _out, err = self.tool("--continue")
        self.assert_kept(code, err, 2, "the check says no")
        self.on_check = lambda prep: 0
        self.assert_finished(self.tool("--continue"))
        self.assertEqual(self.checks, ["check", "check"])

    def test_a_check_that_edits_a_tracked_file_refuses(self):
        self.conflict()
        self.resolve()
        self.on_check = lambda prep: (prep / "base.txt").write_text("rewritten\n") and 0
        code, _out, err = self.tool("--continue")
        self.assert_kept(code, err, says="base.txt")

    def test_no_gate_task_pushes_nothing(self):
        self.conflict()
        self.resolve()
        self.gate = None
        code, _out, err = self.tool("--continue")
        self.assert_kept(code, err, says="gate_task")

    def test_a_gate_opened_during_the_check_stops_the_push(self):
        self.conflict()
        self.resolve()

        def opens(_prep):
            git_dir = sh(self.impl, "rev-parse", "--absolute-git-dir")
            Path(git_dir, "LANE3_ACTIVE").write_text("")
            return 0
        self.on_check = opens
        code, _out, err = self.tool("--continue")
        self.assert_kept(code, err, says="a Lane 3 gate is open")

    def test_a_local_branch_that_cannot_follow_is_found_before_the_push(self):
        self.conflict()
        self.resolve()
        (self.impl / "base.txt").write_text("dirty\n")
        code, _out, err = self.tool("--continue")
        self.assert_kept(code, err, 3, "is dirty")
        self.assertEqual(self.checks, [])
        sh(self.impl, "checkout", "--", "base.txt")
        local = commit(self.impl, "local.txt", "l\n", "unpushed")
        code, _out, err = self.tool("--continue")
        self.assertEqual(code, 3, err)
        self.assertEqual((self.origin_branch(), self.local_branch()), (self.branch_sha, local))

    def test_a_moved_origin_branch_refuses(self):
        self.conflict()
        self.resolve()
        moved = commit(self.impl, "more.txt", "m\n", "lane 2 pushes")
        sh(self.impl, "push", "-q", "origin", BRANCH)
        code, _out, err = self.tool("--continue")
        self.assertEqual(code, 1, err)
        self.assertIn(str(self.prep), err)
        self.assertEqual(self.origin_branch(), moved)
        self.assertEqual((self.prep / "feature.txt").read_text(), "both\n")

    def test_a_moved_main_is_reported_after_the_push(self):
        self.conflict()
        self.resolve()
        self.on_check = lambda prep: self.on_main({"later.txt": "l\n"}) or 0
        out = self.assert_finished(self.tool("--continue"))
        main = sh(self.origin, "rev-parse", "refs/heads/main")
        self.assertIn(f"main-moved={main}\n", out)

    # ---- what a kept conflict refuses, and how it ends

    def test_every_other_run_refuses_while_a_conflict_is_kept(self):
        self.conflict()
        self.resolve()
        for flag in ((), ("--check",), ("--keep-conflict",)):
            with self.subTest(flag=flag):
                code, out, err = self.tool(*flag)
                self.assert_kept(code, out + err, says="--continue")
                self.assertIn("--abort", out + err)
                self.assertEqual((self.prep / "feature.txt").read_text(), "both\n")

    def test_abort_leaves_everything_as_it_was(self):
        def seen():
            git_dir = Path(sh(self.repo, "rev-parse", "--absolute-git-dir"))
            return (self.origin_branch(), self.local_branch(), sh(self.repo, "worktree", "list"),
                    sorted(p.name for p in git_dir.glob("lane1-rebase*")),
                    sorted(p.name for p in (git_dir / "worktrees").iterdir()))
        self.on_branch({"feature.txt": "branch\n"}, "branch edits")
        self.on_main({"feature.txt": "main\n"})
        before = seen()
        self.keep()
        self.resolve()
        self.assertNotEqual(seen(), before)
        self.assertEqual(self.tool("--abort")[0], 0)
        self.assertEqual(seen(), before)
        self.assertFalse(self.prep.exists())
        code, out, _err = self.tool("--abort")
        self.assertEqual(code, 0)
        self.assertIn("nothing to abort", out)

    def test_a_crash_after_the_push_finishes_without_a_second_push(self):
        self.conflict()
        self.resolve()
        with mock.patch.object(lane1_rebase, "move_local_ref", side_effect=RuntimeError("crash")):
            with self.assertRaises(RuntimeError):
                self.tool("--continue")
        pushed = self.origin_branch()
        self.assertNotEqual(pushed, self.branch_sha)
        code, _out, err = self.tool("--abort")
        self.assertEqual(code, 1)
        self.assertIn(f"already pushed at `{pushed}`; run --continue", err)
        with mock.patch.object(lane1_rebase, "push", side_effect=AssertionError("pushed again")):
            self.assert_finished(self.tool("--continue"))
        self.assertEqual((self.origin_branch(), self.checks), (pushed, ["check"]))

    def test_a_refused_push_is_pushed_by_the_next_continue(self):
        self.conflict()
        self.resolve()
        with mock.patch.object(lane1_rebase, "push", side_effect=lane1_rebase.Exit(5, "hook")):
            code, _out, err = self.tool("--continue")
        self.assert_kept(code, err, 5)
        self.assert_finished(self.tool("--continue"))
        self.assertEqual(self.checks, ["check"])

    def test_a_kept_rebase_finished_by_hand_refuses(self):
        self.conflict()
        self.resolve()
        sh(self.prep, "add", "feature.txt")
        sh(self.prep, "-c", "core.editor=true", "rebase", "--continue")
        code, _out, err = self.tool("--continue")
        self.assert_kept(code, err, says=str(self.prep))

    def test_continue_with_nothing_kept_or_another_branch_refuses(self):
        self.assertEqual(self.tool("--continue")[0], 1)
        self.conflict()
        err = io.StringIO()
        with contextlib.redirect_stderr(err):
            code = lane1_rebase.main(["--continue", str(self.repo), str(ISSUE), "feat/7-other"])
        self.assert_kept(code, err.getvalue(), says=BRANCH)

    def test_an_unreadable_state_can_only_be_aborted(self):
        self.conflict()
        self.state.write_text("{")
        code, _out, err = self.tool("--continue")
        self.assert_kept(code, err, says="unreadable")
        self.assertEqual(self.tool("--abort")[0], 0)
        self.assertFalse(self.prep.exists() or self.state.exists())

    # ---- generated files

    def test_a_hand_resolution_rebuilds_every_generated_file(self):
        self.declared = {"gen.txt": "gen"}
        self.on_branch({"src1.txt": "branch\n", "gen.txt": "stale\n"}, "feature")
        self.on_main({"src1.txt": "main\n", "src2.txt": "b\n"})
        self.keep()
        self.resolve("src1.txt")
        out = self.assert_finished(self.tool("--continue"))
        self.assertIn("regenerated=gen.txt\n", out)
        self.assertEqual(self.on_origin("gen.txt"), "src1.txt\nsrc2.txt")
        self.assertEqual(self.checks, ["prov", "gen", "check"])

    def test_nothing_resolved_by_hand_rebuilds_only_what_conflicted(self):
        self.declared = {"gen.txt": "gen", "other.txt": "other"}
        self.on_branch({"src1.txt": "a\n", "gen.txt": "src1.txt\n"}, "feature")
        self.on_main({"src2.txt": "b\n", "gen.txt": "src2.txt\n"})
        code, _out, err = self.tool("--keep-conflict")
        self.assertEqual(code, 0, err)
        self.assertEqual(self.checks, ["prov", "gen"])

    def test_a_failed_regeneration_is_kept_and_run_again(self):
        self.declared = {"gen.txt": "gen"}
        self.conflict()
        self.resolve()
        real = lane1_rebase._regenerate
        with mock.patch.object(lane1_rebase, "_regenerate", side_effect=lane1_rebase.Exit(2, "boom")):
            code, _out, err = self.tool("--continue")
        self.assert_kept(code, err, 2, "boom")
        self.assertIs(lane1_rebase._regenerate, real)
        self.assert_finished(self.tool("--continue"))

    def test_a_generated_file_beside_a_hand_conflict_is_not_a_hand_path(self):
        self.declared = {"gen.txt": "gen"}
        self.on_branch({"src1.txt": "branch\n", "gen.txt": "src1.txt\n"}, "feature")
        self.on_main({"src1.txt": "main\n", "gen.txt": "x\n"})
        self.assertNotIn("gen.txt", self.keep())
        self.resolve("src1.txt")
        self.assertIn("conflict-resolved=src1.txt\n", self.assert_finished(self.tool("--continue")))

    # ---- the PASS

    def test_a_hand_resolved_head_never_carries(self):
        self.on_branch({PKG: pkg("2.9.41")}, "bump")
        self.read_bodies()
        passed = self.branch_sha
        self.bodies = [L2D, gate("PASS", passed)]
        self.on_main({PKG: pkg("2.9.42")})
        self.keep()
        self.resolve(PKG, pkg("2.9.43"))
        out = self.assert_finished(self.tool("--continue"))
        resolved = self.origin_branch()
        self.assertIn("carry-forward=no\n", out)
        self.assertEqual(self.record(), {"issue": ISSUE, "passed_sha": passed,
                                         "rebased_shas": [], "resolved_shas": [resolved]})
        # A clean rebase of that head does not carry either.
        self.on_main({"main2.txt": "m\n"})
        code, out, err = self.tool()
        self.assertEqual(code, 0, err)
        self.assertIn("carry-forward=no\n", out)
        self.assertEqual(self.record()["resolved_shas"], [resolved, self.origin_branch()])
        # Nor with a Lane 3 spec, not a PASS, as the newest marker.
        self.bodies.append(SPEC)
        self.on_main({"main3.txt": "m\n"})
        code, out, err = self.tool()
        self.assertEqual(code, 0, err)
        self.assertIn("carry-forward=no\n", out)
        self.assertEqual(self.record()["resolved_shas"][-1], self.origin_branch())
        # A new PASS on the head starts over.
        self.bodies.append(gate("PASS", self.origin_branch()))
        self.on_main({"main4.txt": "m\n"})
        code, out, err = self.tool()
        self.assertEqual(code, 0, err)
        self.assertNotIn("carry-forward", out)
        self.assertEqual((self.record()["rebased_shas"], self.record()["resolved_shas"]),
                         ([self.origin_branch()], []))

    def test_a_resolution_with_no_pass_leaves_no_record(self):
        self.conflict()
        self.resolve()
        self.assertNotIn("carry-forward", self.assert_finished(self.tool("--continue")))
        self.assertIsNone(self.record())


class RegenerateConfigTests(unittest.TestCase):
    """F1057 pass 2: regenerate_config, unmocked, against the live projects.toml."""

    def config_for(self, url):
        with tempfile.TemporaryDirectory() as tmp:
            subprocess.run(["git", "init", "-q", tmp], check=True)
            sh(tmp, "remote", "add", "origin", url)
            return lane1_rebase.regenerate_config(tmp)

    def test_hrse_https_and_ssh_remotes_resolve_the_declaration(self):
        for url in ("https://github.com/vitalharmony/hrse.git", "git@github.com:vitalharmony/hrse.git"):
            with self.subTest(url=url):
                declared, provision = self.config_for(url)
                self.assertEqual(declared["design-system.baseline.toml"], "design-system-ratchet --update")
                self.assertEqual(provision, "worktree-provision")

    def test_a_project_declaring_nothing_yields_nothing(self):
        # harmonic-forge#1950: forge now declares its docs/reference files, so
        # the project declaring nothing is cymagraph-infra.
        self.assertEqual(self.config_for("https://github.com/vitalharmony/cymagraph-infra.git"), ({}, None))


if __name__ == "__main__":
    unittest.main()
