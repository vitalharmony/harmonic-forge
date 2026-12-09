"""harmonic-forge#1577 AC5 / TC5: single-use consent tickets minted by
batch_gate and spent by close_gate.shim_verdict for a lane's close or merge."""
import io
import json
import os
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE))
import consent_ticket as ct  # noqa: E402

SESSION = "11111111-2222-3333-4444-555555555555"
OTHER = "99999999-2222-3333-4444-555555555555"
REPO = "vitalharmony/hrse"


def _home_project(repo, manifest=None):
    """A hermetic stand-in for manifest_scope.home_project: the suite runs with
    no real projects.toml, so a vitalharmony repo is a home project here."""
    return object() if str(repo).lower().startswith("vitalharmony/") else None


def _hermetic(case):
    """Patch manifest_scope.home_project for one test case's duration."""
    sys.path.insert(0, str(HERE.parent / "onboard"))
    import manifest_scope  # noqa: PLC0415
    patcher = mock.patch.object(manifest_scope, "home_project", _home_project)
    patcher.start()
    case.addCleanup(patcher.stop)
    # The mise task environment exports GH_REPO (the checkout's own repo), and
    # gh_argv refuses a -R that disagrees with GH_REPO, so a test naming
    # vitalharmony/hrse bound nothing under the suite. A live hook process sets
    # neither variable.
    env = mock.patch.dict(os.environ)
    env.start()
    case.addCleanup(env.stop)
    for name in ("GH_REPO", "GH_HOST"):
        os.environ.pop(name, None)


class Tickets(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self._tmp.cleanup)
        self.root = Path(self._tmp.name)

    def test_ticket_spent_once(self):
        ct.mint(SESSION, REPO, 12, "issue", now=1000, root=self.root)
        self.assertTrue(ct.spend(SESSION, REPO, 12, "issue", now=1001, root=self.root))
        self.assertFalse(ct.spend(SESSION, REPO, 12, "issue", now=1002, root=self.root))

    def test_ttl_is_fifteen_minutes(self):
        ct.mint(SESSION, REPO, 12, "issue", now=0, root=self.root)
        self.assertTrue(ct.spend(SESSION, REPO, 12, "issue", now=14 * 60, root=self.root))
        ct.mint(SESSION, REPO, 12, "issue", now=0, root=self.root)
        self.assertFalse(ct.spend(SESSION, REPO, 12, "issue", now=16 * 60, root=self.root))

    def test_another_session_repo_number_or_kind_is_refused(self):
        ct.mint(SESSION, REPO, 12, "issue", now=0, root=self.root)
        for args in ((OTHER, REPO, 12, "issue"), (SESSION, "vitalharmony/harmonic-forge", 12, "issue"),
                     (SESSION, REPO, 13, "issue"), (SESSION, REPO, 12, "pr")):
            self.assertFalse(ct.spend(*args, now=1, root=self.root), args)
        self.assertTrue(ct.spend(SESSION, REPO, 12, "issue", now=1, root=self.root))

    def test_repo_case_is_folded(self):
        ct.mint(SESSION, "VitalHarmony/HRSE", 12, "issue", now=0, root=self.root)
        self.assertTrue(ct.spend(SESSION, REPO, 12, "issue", now=1, root=self.root))

    def test_bad_keys_never_name_a_file(self):
        for args in (("../x", REPO, 1, "issue"), (SESSION, "../../etc", 1, "issue"),
                     (SESSION, REPO, "1/2", "issue"), (SESSION, REPO, 1, "merge")):
            with self.assertRaises(ct.TicketError):
                ct.mint(*args, root=self.root)
            self.assertFalse(ct.spend(*args, root=self.root))

    def test_required_in_a_lane_or_on_a_lane_slot(self):
        self.assertTrue(ct.required({"LANE": "2"}))
        self.assertTrue(ct.required({"GH_CONFIG_DIR": "/h/.config/gh-accounts/vitalharmony-lane3/"}))
        self.assertTrue(ct.required({"LANE": "1", "GH_TOKEN": "preset"}))
        self.assertFalse(ct.required({}))
        self.assertFalse(ct.required({"GH_CONFIG_DIR": "/h/.config/gh-accounts/vitalharmony"}))


class Targets(unittest.TestCase):
    def setUp(self):
        _hermetic(self)

    def test_bound_forms_mint_and_unbound_forms_do_not(self):
        import batch_auth
        with mock.patch.object(batch_auth, "cwd_repo", return_value="vitalharmony/harmonic-forge"):
            self.assertEqual(ct.targets("gh issue close 12 -R vitalharmony/hrse", "/x"),
                             [("vitalharmony/hrse", 12, "issue")])
            self.assertEqual(ct.targets("gh pr merge 7 --repo vitalharmony/hrse --squash", "/x"),
                             [("vitalharmony/hrse", 7, "pr")])
            self.assertEqual(ct.targets("gh issue close 12", "/x"),
                             [("vitalharmony/harmonic-forge", 12, "issue")])
            for unbound in ("gh issue close https://github.com/vitalharmony/hrse/issues/12",
                            "gh issue close 12 --hostname example.com",
                            "gh issue close 12 -R someone/else",
                            "gh api -X PATCH repos/vitalharmony/hrse/issues/12 -f state=closed",
                            "gh pr merge --squash",
                            "cd /home/u/hrse && gh issue close 12",
                            "pushd /home/u/hrse; gh pr merge 7 --squash"):
                self.assertEqual(ct.targets(unbound, "/x"), [], unbound)

    def test_d20_wrapper_spellings_mint_nothing(self):
        # AC5: every D20 wrapper spelling is refused with no ticket
        # (harmonic-forge#1577 pass 1, survivor 8).
        import batch_auth
        close = "gh issue close 12 -R vitalharmony/hrse"
        spellings = [f"xargs {close}", f"env -C /tmp {close}", f"env -S '{close}'",
                     f"setsid {close}", f"flock /tmp/f {close}", f"ionice -c3 {close}",
                     f"taskset -c 0 {close}", f"chrt -b 0 {close}", f"script -qc '{close}'",
                     f"bash -ec '{close}'", f"bash -c -- '{close}'", f"sh -xc '{close}'",
                     f"eval '{close}'", f"sudo {close}", f"unbuffer {close}", f"watch {close}",
                     f"mise exec -- {close}", f"uv run {close}",
                     "python3 -c \"import subprocess; subprocess.run(['gh','issue','close','12'])\"",
                     f"rtk {close}"]
        with mock.patch.object(batch_auth, "cwd_repo", return_value="vitalharmony/harmonic-forge"):
            for spelling in spellings:
                self.assertEqual(ct.targets(spelling, "/x"), [], spelling)


class GateMints(unittest.TestCase):
    """batch_gate mints on allow and ask, never on deny."""

    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self._tmp.cleanup)
        self.env = mock.patch.dict(os.environ, {"HF_CONSENT_DIR": self._tmp.name})
        self.env.start()
        self.addCleanup(self.env.stop)
        _hermetic(self)

    def run_gate(self, decision):
        import batch_auth
        import batch_gate
        payload = {"tool_name": "Bash", "session_id": SESSION, "cwd": "/x",
                   "tool_input": {"command": "gh issue close 12 -R vitalharmony/hrse"}}
        out = io.StringIO()
        with mock.patch.object(batch_auth, "decide", return_value=(decision, "r")), \
             mock.patch.object(sys, "stdin", io.StringIO(json.dumps(payload))), \
             mock.patch.object(sys, "stdout", out):
            batch_gate._gate(None)
        return json.loads(out.getvalue())["hookSpecificOutput"]["permissionDecision"]

    def test_mints_on_allow_and_ask_not_deny(self):
        for decision, minted in (("deny", False), ("ask", True), ("allow", True)):
            self.assertEqual(self.run_gate(decision), decision)
            self.assertEqual(ct.spend(SESSION, REPO, 12, "issue"), minted, decision)


class ShimSpends(unittest.TestCase):
    """close_gate._consent_verdict: a lane's bound close needs a live ticket."""

    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self._tmp.cleanup)
        self.root = Path(self._tmp.name)

    def verdict(self, env, repo=REPO):
        import close_gate
        import gh_argv
        target = gh_argv.Target(repo, "12", "issue", False, ("gh", "issue", "close", "12"))
        with mock.patch.dict(os.environ, {"HF_CONSENT_DIR": str(self.root)}):
            return close_gate._consent_verdict(target, "/x", env)

    def test_close_without_ticket_refused(self):
        env = {"LANE": "1", "CLAUDE_CODE_SESSION_ID": SESSION}
        out = self.verdict(env)
        self.assertIn("no consent ticket", out)
        self.assertIn("gh issue close 12 -R vitalharmony/hrse", out)
        out = self.verdict({**env, "GH_TOKEN": "preset-by-caller"})
        self.assertIn("no consent ticket", out)

    def test_live_ticket_passes_once(self):
        env = {"LANE": "1", "CLAUDE_CODE_SESSION_ID": SESSION}
        ct.mint(SESSION, REPO, 12, "issue", root=self.root)
        self.assertIsNone(self.verdict(env))
        self.assertIn("no consent ticket", self.verdict(env))

    def test_other_sessions_ticket_refused(self):
        ct.mint(OTHER, REPO, 12, "issue", root=self.root)
        self.assertIn("no consent ticket", self.verdict({"LANE": "2", "CLAUDE_CODE_SESSION_ID": SESSION}))

    def test_outside_a_lane_no_ticket_is_needed(self):
        self.assertIsNone(self.verdict({}))


class ShimVerdictSpends(unittest.TestCase):
    """close_gate.shim_verdict reaches the ticket check with LANE set, once the
    other gates pass (harmonic-forge#1577 pass 1, survivor 6)."""

    def setUp(self):
        _hermetic(self)
        self._tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self._tmp.cleanup)
        self.root = Path(self._tmp.name)
        import block_data_migration_close as migration
        import block_missing_preclose_inspection as preclose
        import block_undetermined_phase_close as phase
        for patcher in (mock.patch.object(preclose, "decide_targets", return_value=[]),
                        mock.patch.object(phase, "segment_verdict", return_value=[]),
                        mock.patch.object(migration, "decide_target", return_value=None)):
            patcher.start()
            self.addCleanup(patcher.stop)

    def shim(self, env):
        import close_gate
        argv = ["issue", "close", "12", "-R", REPO]
        with mock.patch.dict(os.environ, {"HF_CONSENT_DIR": str(self.root), **env}):
            return close_gate.shim_verdict(argv, cwd="/x", real_gh="/bin/true")

    def test_a_lane_close_through_the_shim_needs_a_ticket(self):
        env = {"LANE": "1", "CLAUDE_CODE_SESSION_ID": SESSION}
        self.assertIn("no consent ticket", self.shim(env))
        ct.mint(SESSION, REPO, 12, "issue", root=self.root)
        self.assertIsNone(self.shim(env))
        self.assertIn("no consent ticket", self.shim(env))


if __name__ == "__main__":
    unittest.main()
