"""harmonic-forge#1577 AC5 / TC5: single-use consent tickets minted by
batch_gate and spent by close_gate.shim_verdict for a lane's close or merge.
The key is the command's own words: a literal number and `-R owner/repo`
(sticky-wicket REFORGE after preclose pass 2)."""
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
REPO = "vitalharmony/hrse"
ARGV = ("issue", "close", "12", "-R", REPO)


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
    # The mise task environment exports GH_REPO (the checkout's own repo). -R now
    # wins over it (reforge pass 1 fixes, survivor 8), but a bare-number case
    # would still bind it, and a live hook process sets neither variable.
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
        ct.mint(REPO, 12, "issue", ARGV, now=1000, root=self.root)
        self.assertTrue(ct.spend(REPO, 12, "issue", ARGV, now=1001, root=self.root))
        self.assertFalse(ct.spend(REPO, 12, "issue", ARGV, now=1002, root=self.root))

    def test_two_argvs_for_one_target_keep_both_tickets(self):
        # Reforge pass 2, survivor 4: the file name carries the argv digest, so a
        # second ask for the same target with another argv does not replace the
        # first; spending one consumes both (a mismatched call still voids).
        other = ("issue", "close", "12", "-R", REPO, "--comment", "done")
        ct.mint(REPO, 12, "issue", ARGV, now=1000, root=self.root)
        ct.mint(REPO, 12, "issue", other, now=1000, root=self.root)
        self.assertEqual(len([p for p in self.root.iterdir() if p.name.endswith(".json")]), 2)
        self.assertTrue(ct.spend(REPO, 12, "issue", ARGV, now=1001, root=self.root))
        self.assertEqual([p for p in self.root.iterdir() if p.name.endswith(".json")], [])
        self.assertFalse(ct.spend(REPO, 12, "issue", other, now=1002, root=self.root))

    def test_a_spend_never_takes_a_ticket_whose_repo_extends_the_prefix(self):
        # Post-verdict check, survivor 3: repo `repo_12_issue_suffix` #17 has a file
        # name starting with example/repo#12's prefix; spending #12 leaves it alone.
        other = ("issue", "close", "17", "-R", "example/repo_12_issue_suffix")
        ct.mint("example/repo_12_issue_suffix", 17, "issue", other, now=1000, root=self.root)
        self.assertFalse(ct.spend("example/repo", 12, "issue", ARGV, now=1001, root=self.root))
        self.assertTrue(ct.spend("example/repo_12_issue_suffix", 17, "issue", other, now=1002,
                                 root=self.root))

    def test_ttl_is_sixty_minutes(self):
        # Reforge, pass 2 survivor 3: the clock runs while the operator answers
        # the ask, so 15m01s still passes; past 60 minutes is refused (residual c).
        ct.mint(REPO, 12, "issue", ARGV, now=0, root=self.root)
        self.assertTrue(ct.spend(REPO, 12, "issue", ARGV, now=15 * 60 + 1, root=self.root))
        ct.mint(REPO, 12, "issue", ARGV, now=0, root=self.root)
        self.assertTrue(ct.spend(REPO, 12, "issue", ARGV, now=60 * 60, root=self.root))
        ct.mint(REPO, 12, "issue", ARGV, now=0, root=self.root)
        self.assertFalse(ct.spend(REPO, 12, "issue", ARGV, now=60 * 60 + 1, root=self.root))

    def test_another_repo_number_or_kind_is_refused(self):
        ct.mint(REPO, 12, "issue", ARGV, now=0, root=self.root)
        for args in (("vitalharmony/harmonic-forge", 12, "issue"),
                     (REPO, 13, "issue"), (REPO, 12, "pr")):
            self.assertFalse(ct.spend(*args, ARGV, now=1, root=self.root), args)
        self.assertTrue(ct.spend(REPO, 12, "issue", ARGV, now=1, root=self.root))

    def test_another_argv_for_the_same_target_is_refused_and_voids_it(self):
        # Reforge pass 1 fixes, survivor 2: the ticket binds the exact approved
        # argv; a call with other flags is refused and uses the ticket up.
        ct.mint(REPO, 12, "issue", ARGV, now=0, root=self.root)
        self.assertFalse(ct.spend(REPO, 12, "issue", ARGV + ("--reason", "not planned"),
                                  now=1, root=self.root))
        self.assertFalse(ct.spend(REPO, 12, "issue", ARGV, now=2, root=self.root))

    def test_void_session_voids_only_that_sessions_tickets(self):
        ct.mint(REPO, 12, "issue", ARGV, session="a", now=0, root=self.root)
        ct.mint(REPO, 13, "issue", ARGV, session="b", now=0, root=self.root)
        self.assertEqual(ct.void_session("a", root=self.root), 1)
        self.assertFalse(ct.spend(REPO, 12, "issue", ARGV, now=1, root=self.root))
        self.assertTrue(ct.spend(REPO, 13, "issue", ARGV, now=1, root=self.root))

    def test_repo_case_is_folded(self):
        ct.mint("VitalHarmony/HRSE", 12, "issue", ARGV, now=0, root=self.root)
        self.assertTrue(ct.spend(REPO, 12, "issue", ARGV, now=1, root=self.root))

    def test_bad_keys_never_name_a_file(self):
        for args in (("../../etc", 1, "issue"), ("vitalharmony/..", 1, "issue"),
                     (REPO, "1/2", "issue"), (REPO, 1, "merge")):
            with self.assertRaises(ct.TicketError):
                ct.mint(*args, ARGV, root=self.root)
            self.assertFalse(ct.spend(*args, ARGV, root=self.root))

    def test_required_in_a_lane_or_on_a_lane_slot(self):
        self.assertTrue(ct.required({"LANE": "2"}))
        self.assertTrue(ct.required({"GH_CONFIG_DIR": "/h/.config/gh-accounts/vitalharmony-lane3/"}))
        self.assertTrue(ct.required({"LANE": "1", "GH_TOKEN": "preset"}))
        self.assertFalse(ct.required({}))
        self.assertFalse(ct.required({"GH_CONFIG_DIR": "/h/.config/gh-accounts/vitalharmony"}))

    def test_named_repo_spellings(self):
        verb = ["issue", "close", "12"]
        for tail in (["-R", REPO], [f"-R{REPO}"], ["--repo", REPO], [f"--repo={REPO}"],
                     ["-R", f"github.com/{REPO}"], ["-R", "VitalHarmony/HRSE"]):
            self.assertTrue(ct.named_repo(verb + tail, REPO), tail)
        for tail in ([], ["-R", "vitalharmony/x"], ["--", "-R", REPO], ["-R"]):
            self.assertFalse(ct.named_repo(verb + tail, REPO), tail)
        self.assertFalse(ct.named_repo(verb + ["-R", REPO], None))


class Targets(unittest.TestCase):
    def setUp(self):
        _hermetic(self)

    def test_bound_forms_mint_and_unbound_forms_do_not(self):
        self.assertEqual(ct.targets("gh issue close 12 -R vitalharmony/hrse"),
                         [("vitalharmony/hrse", 12, "issue", ARGV)])
        self.assertEqual(ct.targets("gh pr merge 7 --repo vitalharmony/hrse --squash"),
                         [("vitalharmony/hrse", 7, "pr", ("pr", "merge", "7", "--repo", REPO, "--squash"))])
        for unbound in ("gh issue close 12",
                        "gh issue close https://github.com/vitalharmony/hrse/issues/12",
                        "gh issue close 12 --hostname example.com",
                        "gh api -X PATCH repos/vitalharmony/hrse/issues/12 -f state=closed",
                        "gh pr merge --squash",
                        "GH_REPO=vitalharmony/hrse gh issue close 12"):
            self.assertEqual(ct.targets(unbound), [], unbound)

    def test_a_shell_rewritten_word_mints_nothing(self):
        # Reforge pass 2, survivor 2: the shim digests the argv gh receives, after
        # the shell expands `$SHA`; the hook sees the word `$SHA`. Only literal
        # words mint, so the two digests can never disagree.
        sha = "f" * 40
        literal = f"gh pr merge 7 -R {REPO} --squash --match-head-commit {sha}"
        self.assertEqual(len(ct.targets(literal)), 1)
        for rewritten in ("gh pr merge 7 -R vitalharmony/hrse --squash --match-head-commit $SHA",
                          "gh pr merge 7 -R vitalharmony/hrse --match-head-commit $(git rev-parse HEAD)",
                          "gh pr merge 7 -R vitalharmony/hrse --match-head-commit `git rev-parse HEAD`",
                          "gh issue close $N -R vitalharmony/hrse",
                          "gh issue close 12 -R vitalharmony/hrse 2>/dev/null",
                          "gh issue close 12 -R vitalharmony/hrse --comment ~/done",
                          "gh issue close 12 -R vitalharmony/hrse --comment=review{ed,ing}",
                          "gh issue close 12 -R vitalharmony/hrse --comment=done*",
                          # Post-verdict check 2: bash joins a backslash-newline
                          # continuation, so the word the hook sees is not gh's.
                          'gh issue close 12 -R vitalharmony/hrse --comment "done \\\n now"',
                          "gh issue close 12 -R vitalharmony/hrse --comment done\\\nnow"):
            self.assertEqual(ct.targets(rewritten), [], rewritten)
            self.assertEqual(ct.closes_and_merges(rewritten), 1, rewritten)

    def test_a_literal_mint_spends_and_an_expanded_argv_does_not(self):
        # The end-to-end shape survivor 2 named: a ticket minted for the literal
        # argv spends for exactly that argv, never for another SHA.
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            sha = "f" * 40
            (target,) = ct.targets(f"gh pr merge 7 -R {REPO} --squash --match-head-commit {sha}")
            repo, number, kind, argv = target
            ct.mint(repo, number, kind, argv, root=root)
            moved = tuple("e" * 40 if w == sha else w for w in argv)
            self.assertFalse(ct.spend(repo, number, kind, moved, root=root))
            ct.mint(repo, number, kind, argv, root=root)
            self.assertTrue(ct.spend(repo, number, kind, argv, root=root))

    def test_cross_account_repo_mints(self):
        # Reforge pass 1, survivor 4 (operator ruling): a repo that is not a home
        # project (kenekted, LeasePAL-ML) binds like a home one, so an approved
        # close or merge there is not refused at the shim for want of a ticket.
        for repo in ("kenekted/kenekted-platform", "LeasePAL-ML/LeasePAL-App-Prototype",
                     "someone/else"):
            self.assertEqual(ct.targets(f"gh pr merge 12 -R {repo}"),
                             [(repo, 12, "pr", ("pr", "merge", "12", "-R", repo))], repo)

    def test_cwd_is_never_read(self):
        # Reforge, pass 2 survivors 2 and 5 and X5: no side resolves the
        # checkout's repo, so neither its time budget nor a directory change
        # can move a key. A -R target binds the same after a cd.
        import batch_auth
        with mock.patch.object(batch_auth, "cwd_repo", side_effect=AssertionError("cwd read")):
            self.assertEqual(ct.targets("gh issue close 12"), [])
            self.assertEqual(ct.targets("env --chdir=/home/u/hrse gh issue close 12"), [])
            self.assertEqual(ct.targets("cd /home/u/hrse && gh issue close 12 -R vitalharmony/hrse"),
                             [("vitalharmony/hrse", 12, "issue", ARGV)])

    def test_d20_wrapper_spellings_mint_nothing(self):
        # AC5: every D20 wrapper spelling is refused with no ticket
        # (harmonic-forge#1577 pass 1, survivor 8).
        close = "gh issue close 12 -R vitalharmony/hrse"
        spellings = [f"xargs {close}", f"env -C /tmp {close}", f"env -S '{close}'",
                     f"setsid {close}", f"flock /tmp/f {close}", f"ionice -c3 {close}",
                     f"taskset -c 0 {close}", f"chrt -b 0 {close}", f"script -qc '{close}'",
                     f"bash -ec '{close}'", f"bash -c -- '{close}'", f"sh -xc '{close}'",
                     f"eval '{close}'", f"sudo {close}", f"unbuffer {close}", f"watch {close}",
                     f"mise exec -- {close}", f"uv run {close}",
                     "python3 -c \"import subprocess; subprocess.run(['gh','issue','close','12'])\"",
                     f"rtk {close}"]
        for spelling in spellings:
            self.assertEqual(ct.targets(spelling), [], spelling)


class GateMints(unittest.TestCase):
    """batch_gate mints on allow and ask, never on deny."""

    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self._tmp.cleanup)
        self.env = mock.patch.dict(os.environ, {"HF_CONSENT_DIR": self._tmp.name})
        self.env.start()
        self.addCleanup(self.env.stop)
        _hermetic(self)

    def run_gate(self, decision, command="gh issue close 12 -R vitalharmony/hrse", session=SESSION,
                 agent_id=None):
        import batch_auth
        import batch_gate
        payload = {"tool_name": "Bash", "session_id": session, "cwd": "/x",
                   "tool_input": {"command": command}}
        if agent_id is not None:
            payload["agent_id"] = agent_id
        out = io.StringIO()
        with mock.patch.object(batch_auth, "decide", return_value=None if decision is None else (decision, "r")), \
             mock.patch.object(sys, "stdin", io.StringIO(json.dumps(payload))), \
             mock.patch.object(sys, "stdout", out):
            batch_gate._gate(None)
        text = out.getvalue()
        return json.loads(text)["hookSpecificOutput"]["permissionDecision"] if text else None

    def test_mints_on_allow_and_ask_not_deny(self):
        for decision, minted in (("deny", False), ("ask", True), ("allow", True)):
            self.assertEqual(self.run_gate(decision), decision)
            self.assertEqual(ct.spend(REPO, 12, "issue", ARGV), minted, decision)

    def test_a_ticket_lives_for_one_bash_call(self):
        # Reforge pass 1 fixes, survivor 1: batch_gate asks (minting), a sibling
        # hook denies, so the merge never runs and the operator is never asked.
        # The session's next Bash call is a spelling batch_gate cannot read; its
        # own PreToolUse voids the earlier ticket, so the shim finds none.
        merge = "gh pr merge 42 -R vitalharmony/harmonic-forge"
        argv = ("pr", "merge", "42", "-R", "vitalharmony/harmonic-forge")
        self.assertEqual(self.run_gate("ask", command=merge), "ask")
        self.assertIsNone(self.run_gate(None, command=f"G=gh; $G {merge}"))
        self.assertFalse(ct.spend("vitalharmony/harmonic-forge", 42, "pr", argv))

    def test_another_sessions_call_does_not_void(self):
        self.assertEqual(self.run_gate("ask"), "ask")
        self.assertIsNone(self.run_gate(None, command="true", session="other"))
        self.assertTrue(ct.spend(REPO, 12, "issue", ARGV))

    # harmonic-forge#1824: a ticket records its minting thread.
    def test_a_subagent_call_does_not_void_a_main_thread_ticket(self):
        # AC1: the live F1770 failure. The main thread's approved merge is minted,
        # a background subagent of the same session runs a Bash call, and the
        # shim still finds the ticket.
        self.assertEqual(self.run_gate("ask"), "ask")
        self.assertIsNone(self.run_gate(None, command="echo x", agent_id="a1"))
        self.assertTrue(ct.spend(REPO, 12, "issue", ARGV))

    def test_the_main_threads_next_call_voids_its_ticket(self):
        # AC2: a ticket still lives for one Bash call of the thread that minted it.
        self.assertEqual(self.run_gate("ask"), "ask")
        self.assertIsNone(self.run_gate(None, command="echo x"))
        self.assertFalse(ct.spend(REPO, 12, "issue", ARGV))

    def test_a_subagent_unhookable_call_leaves_the_main_ticket(self):
        # Residual (e), pinned: a subagent's `$G` spelling does not void the
        # main thread's ticket.
        self.assertEqual(self.run_gate("ask"), "ask")
        self.assertIsNone(self.run_gate(None, command="G=gh; $G issue close 12 -R vitalharmony/hrse",
                                        agent_id="a1"))
        self.assertTrue(ct.spend(REPO, 12, "issue", ARGV))

    def test_a_subagents_lane_close_or_merge_is_denied_and_mints_nothing(self):
        # Sticky-wicket PATCH (operator decision 24): a subagent never closes or
        # merges, in a lane or not, so no subagent ticket ever exists.
        os.environ["LANE"] = "1"
        merge = "gh pr merge 42 -R vitalharmony/harmonic-forge"
        merge_argv = ("pr", "merge", "42", "-R", "vitalharmony/harmonic-forge")
        for decision in ("allow", "ask"):
            for command, repo, number, kind, argv in (
                    ("gh issue close 12 -R vitalharmony/hrse", REPO, 12, "issue", ARGV),
                    (merge, "vitalharmony/harmonic-forge", 42, "pr", merge_argv)):
                with self.subTest(decision=decision, command=command):
                    self.assertEqual(self.run_gate(decision, command=command, agent_id="a1"), "deny")
                    self.assertEqual(list(Path(self._tmp.name).iterdir()), [])
                    self.assertFalse(ct.spend(repo, number, kind, argv))

    def test_a_subagent_call_voids_only_subagent_tickets(self):
        # Sticky-wicket PATCH item 2 (issuecomment-7610392145): defense in depth.
        # A subagent call voids the session's subagent-minted tickets, never a
        # main-thread one (AC1), and never another session's.
        close13 = ("issue", "close", "13", "-R", REPO)
        close14 = ("issue", "close", "14", "-R", REPO)
        ct.mint(REPO, 12, "issue", ARGV, session=SESSION)
        ct.mint(REPO, 13, "issue", close13, session=SESSION, agent="a1")
        ct.mint(REPO, 14, "issue", close14, session="other", agent="a1")
        self.assertEqual(ct.void_session(SESSION, "a2"), 1)
        self.assertEqual(ct.void_session(SESSION, "a1"), 0)
        self.assertTrue(ct.spend(REPO, 12, "issue", ARGV))
        self.assertFalse(ct.spend(REPO, 13, "issue", close13))
        self.assertTrue(ct.spend(REPO, 14, "issue", close14))

    def test_a_subagent_gate_call_voids_a_subagent_ticket_not_the_main_one(self):
        # Item 2 through the hook: a stray subagent ticket is gone at the
        # subagent's next call; the main thread's ticket survives it.
        close13 = ("issue", "close", "13", "-R", REPO)
        self.assertEqual(self.run_gate("ask"), "ask")
        ct.mint(REPO, 13, "issue", close13, session=SESSION, agent="a1")
        self.assertIsNone(self.run_gate(None, command="echo x", agent_id="a1"))
        self.assertTrue(ct.spend(REPO, 12, "issue", ARGV))
        self.assertFalse(ct.spend(REPO, 13, "issue", close13))

    def test_a_subagents_lane_prefixed_merge_outside_a_lane_is_denied_and_mints_nothing(self):
        # Sticky-wicket PATCH item 3 (pass 2 survivor, issuecomment-7610390007): the
        # hook's own environment has no LANE, but the command names a lane slot, so
        # the shim would require (and spend) a ticket. The deny is unconditional.
        os.environ.pop("LANE", None)
        os.environ.pop("GH_CONFIG_DIR", None)
        command = ("GH_CONFIG_DIR=/home/x/.config/gh-vitalharmony-lane1 "
                   "gh pr merge 42 -R vitalharmony/harmonic-forge --squash")
        argv = ("pr", "merge", "42", "-R", "vitalharmony/harmonic-forge", "--squash")
        for decision in ("allow", "ask"):
            with self.subTest(decision=decision):
                self.assertEqual(self.run_gate(decision, command=command, agent_id="a1"), "deny")
                self.assertEqual(list(Path(self._tmp.name).iterdir()), [])
                self.assertFalse(ct.spend("vitalharmony/harmonic-forge", 42, "pr", argv))

    def test_a_subagents_close_outside_a_lane_is_denied(self):
        os.environ.pop("LANE", None)
        os.environ.pop("GH_CONFIG_DIR", None)
        for decision in ("allow", "ask"):
            with self.subTest(decision=decision):
                self.assertEqual(self.run_gate(decision, agent_id="a1"), "deny")
                self.assertEqual(list(Path(self._tmp.name).iterdir()), [])

    def test_an_empty_or_non_string_agent_id_is_the_main_thread(self):
        for agent_id in ("", 7, ["a1"]):
            with self.subTest(agent_id=agent_id):
                self.assertEqual(self.run_gate("ask"), "ask")
                self.assertIsNone(self.run_gate(None, command="echo x", agent_id=agent_id))
                self.assertFalse(ct.spend(REPO, 12, "issue", ARGV))


class ShimSpends(unittest.TestCase):
    """close_gate._consent_verdict: a lane's bound close needs a live ticket."""

    ARGV = ("issue", "close", "12", "-R", REPO)

    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self._tmp.cleanup)
        self.root = Path(self._tmp.name)

    def verdict(self, env, argv=ARGV, repo=REPO):
        import close_gate
        import gh_argv
        target = gh_argv.Target(repo, "12", "issue", False, ("gh", "issue", "close", "12"))
        with mock.patch.dict(os.environ, {"HF_CONSENT_DIR": str(self.root)}):
            return close_gate._consent_verdict(target, list(argv), env)

    def test_close_without_ticket_refused(self):
        out = self.verdict({"LANE": "1"})
        self.assertIn("no consent ticket", out)
        self.assertIn("gh issue close 12 -R vitalharmony/hrse", out)
        self.assertIn("no consent ticket", self.verdict({"LANE": "1", "GH_TOKEN": "preset-by-caller"}))

    def test_live_ticket_passes_once(self):
        ct.mint(REPO, 12, "issue", ARGV, root=self.root)
        self.assertIsNone(self.verdict({"LANE": "1"}))
        self.assertIn("no consent ticket", self.verdict({"LANE": "1"}))

    def test_codex_lane_with_no_session_variable_spends(self):
        # Reforge, pass 2 survivor 1 and X6: a Codex lane has no
        # CLAUDE_CODE_SESSION_ID; the key holds no session, so it spends.
        ct.mint(REPO, 12, "issue", ARGV, root=self.root)
        self.assertIsNone(self.verdict({"LANE": "1", "CLAUDE_CODE_SESSION_ID": ""}))

    def test_a_repo_not_named_with_r_is_refused_even_with_a_ticket(self):
        # A target whose repo came from GH_REPO, or from nowhere, is refused and
        # never resolved; the ticket stays unspent, as the -R control shows.
        ct.mint(REPO, 12, "issue", ARGV, root=self.root)
        bare = ("issue", "close", "12")
        self.assertIn("does not name its repository with -R",
                      self.verdict({"LANE": "1", "GH_REPO": REPO}, argv=bare))
        self.assertIn("does not name its repository with -R",
                      self.verdict({"LANE": "1"}, argv=bare, repo=None))
        self.assertIsNone(self.verdict({"LANE": "1"}))

    def test_a_merge_retype_keeps_its_method_and_head_flags(self):
        # Reforge pass 2, survivor 2: the printed retype is one gh runs as typed.
        import close_gate
        import gh_argv
        target = gh_argv.Target(REPO, "7", "pr", False, ("gh", "pr", "merge", "7"))
        argv = ["pr", "merge", "7", "-R", REPO, "--squash", "--match-head-commit", "f" * 40]
        with mock.patch.dict(os.environ, {"HF_CONSENT_DIR": str(self.root)}):
            out = close_gate._consent_verdict(target, argv, {"LANE": "1"})
        self.assertIn(f"`gh pr merge 7 -R {REPO} --squash --match-head-commit {'f' * 40}`", out)
        argv = ["pr", "merge", "7", "-R", REPO, "--squash=true", "--match-head-commit", "f" * 40]
        with mock.patch.dict(os.environ, {"HF_CONSENT_DIR": str(self.root)}):
            out = close_gate._consent_verdict(target, argv, {"LANE": "1"})
        # harmonic-forge#1814 TC9: the retype emits the effective method's
        # canonical long form.
        self.assertIn(f"`gh pr merge 7 -R {REPO} --squash --match-head-commit {'f' * 40}`", out)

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

    def shim(self, env, argv=("issue", "close", "12", "-R", REPO)):
        import close_gate
        with mock.patch.dict(os.environ, {"HF_CONSENT_DIR": str(self.root), **env}):
            return close_gate.shim_verdict(list(argv), cwd="/x", real_gh="/bin/true")

    def test_a_lane_close_through_the_shim_needs_a_ticket(self):
        env = {"LANE": "1"}
        self.assertIn("no consent ticket", self.shim(env))
        ct.mint(REPO, 12, "issue", ARGV, root=self.root)
        self.assertIsNone(self.shim(env))
        self.assertIn("no consent ticket", self.shim(env))

    def test_a_call_the_gates_refuse_uses_its_ticket(self):
        # Reforge pass 1 fixes, survivor 2: the approved call is refused by the
        # preclose gate; the ticket is spent at that first decision, so neither a
        # retry nor another spelling of the same target can redeem it later.
        import block_missing_preclose_inspection as preclose
        env = {"LANE": "1"}
        ct.mint(REPO, 12, "issue", ARGV, root=self.root)
        with mock.patch.object(preclose, "decide_targets", return_value=["label missing"]):
            self.assertIn("label missing", self.shim(env))
        self.assertIn("no consent ticket", self.shim(env))

    def test_another_argv_cannot_spend_the_approved_calls_ticket(self):
        # Reforge pass 1 fixes, survivor 2: `--admin` (or any other flags) on the
        # same target is not the call the hook approved.
        merge = ("pr", "merge", "5", "-R", REPO, "--squash", "--match-head-commit", "a" * 40)
        ct.mint(REPO, 5, "pr", merge, root=self.root)
        self.assertIn("no consent ticket", self.shim({"LANE": "1"}, argv=("pr", "merge", "5", "-R", REPO, "--admin")))
        self.assertIn("no consent ticket", self.shim({"LANE": "1"}, argv=merge))

    def test_an_inherited_gh_repo_never_overrides_an_explicit_r(self):
        # Reforge pass 1 fixes, survivor 8: -R wins over GH_REPO, as in gh.
        forge = ("issue", "close", "12", "-R", "vitalharmony/harmonic-forge")
        ct.mint("vitalharmony/harmonic-forge", 12, "issue", forge, root=self.root)
        self.assertIsNone(self.shim({"LANE": "1", "GH_REPO": REPO}, argv=forge))

    def test_a_lane_bare_number_close_is_refused_through_the_shim(self):
        ct.mint(REPO, 12, "issue", ARGV, root=self.root)
        self.assertIn("does not name its repository with -R",
                      self.shim({"LANE": "1", "GH_REPO": REPO}, argv=("issue", "close", "12")))


# --- harmonic-forge#1814: one closed grammar, one gh grammar, key agreement ---

CLOSE12 = f"gh issue close 12 -R {REPO}"


class PlainWordsMintAndSpend(unittest.TestCase):
    """The mint side reads `plain_words`, so its words are bash's; the gh-flag
    reads go through `gh_argv.parse` (harmonic-forge#1814)."""

    def setUp(self):
        ShimVerdictSpends.setUp(self)
        os.environ["HF_CONSENT_DIR"] = str(self.root)

    shim = ShimVerdictSpends.shim
    run_gate = GateMints.run_gate

    def test_tc1_a_mid_word_hash_mints_bashs_word_and_the_shim_spends_it(self):
        command = f"{CLOSE12} --comment done#now"
        argv = ("issue", "close", "12", "-R", REPO, "--comment", "done#now")
        self.assertEqual(ct.targets(command), [(REPO, 12, "issue", argv)])
        os.environ["LANE"] = "1"
        self.assertEqual(self.run_gate("ask", command=command), "ask")
        self.assertIsNone(self.shim({"LANE": "1"}, argv=argv))

    def test_tc2_a_repo_after_a_mid_word_hash_mints_bashs_argv(self):
        # harmonic-forge#1840: both readings keep `done#now` and bind `-R`, so the
        # keys agree and the minted argv is bash's
        # (`[issue][close][12][--comment][done#now][-R][vitalharmony/hrse]`).
        import batch_gate
        command = "gh issue close 12 --comment done#now -R vitalharmony/hrse"
        argv = ("issue", "close", "12", "--comment", "done#now", "-R", REPO)
        self.assertEqual(ct.targets(command), [(REPO, 12, "issue", argv)])
        os.environ["LANE"] = "1"
        self.assertIsNone(batch_gate._unmintable(command))

    def test_tc2_the_guard_refuses_an_injected_divergence(self):
        # Step 7b (ii): no natural divergence survives inside plain_words' grammar,
        # so the guard is checked against the pre-#1840 reader (default
        # `commenters`, no pre-pass), which cuts `done#now` at the `#`.
        import shlex

        import batch_auth
        import batch_gate
        import shell_parse

        def pre_1840(command):
            lexer = shlex.shlex(shell_parse.mask_heredoc_bodies(command), posix=True,
                                punctuation_chars=";&|()\n")
            lexer.whitespace_split = True
            lexer.whitespace = lexer.whitespace.replace("\n", "")
            segments = [[]]
            for token in lexer:
                if token and all(char in ";&|()\n" for char in token):
                    if segments[-1]:
                        segments.append([])
                else:
                    segments[-1].append(token)
            return [segment for segment in segments if segment]

        os.environ["LANE"] = "1"
        with mock.patch.object(batch_auth, "command_segments", pre_1840):
            # The key check refuses the first (the old reading binds no repo); the
            # per-target word check refuses the second (the keys agree, the words
            # `done` and `done#now` do not).
            for command in ("gh issue close 12 --comment done#now -R vitalharmony/hrse",
                            "gh issue close 12 -R vitalharmony/hrse --comment done#now"):
                with self.subTest(command=command):
                    self.assertEqual(ct.targets(command), [])
                    self.assertEqual(batch_gate._unmintable(command), batch_gate.DENY_UNMINTABLE)

    def test_tc4_an_unparseable_cluster_is_refused_with_no_retype(self):
        out = self.shim({"LANE": "1"}, argv=("pr", "merge", "7", "-R", REPO, "-sdq"))
        self.assertIn("unknown shorthand flag", out)
        self.assertNotIn("Retype", out)

    def test_tc5_a_clustered_repo_flag_binds_and_spends(self):
        argv = ("pr", "merge", "7", "-dR", REPO)
        (target,) = ct.targets("gh pr merge 7 -dR vitalharmony/hrse")
        self.assertEqual(target, (REPO, 7, "pr", argv))
        ct.mint(*target, root=self.root)
        self.assertIsNone(self.shim({"LANE": "1"}, argv=argv))

    def test_tc7_a_nested_shell_mints_nothing_and_a_lane_denies_it(self):
        import batch_gate
        command = f"bash -c '{CLOSE12}'"
        self.assertEqual(ct.targets(command), [])
        self.assertEqual(ct.closes_and_merges(command), 1)
        os.environ["LANE"] = "1"
        self.assertEqual(batch_gate._unmintable(command), batch_gate.DENY_UNMINTABLE)

    def test_tc11_a_merge_after_a_hash_word_is_read_and_mints(self):
        # harmonic-forge#1840: both readings see bash's two commands
        # (`[issue][close][1][-R][o/rr][--comment][a#b]`, `[pr][merge][6][-R][o/rr][--squash]`),
        # so the ask describes both and each mints its own ticket.
        import batch_gate
        command = "gh issue close 1 -R o/rr --comment a#b; gh pr merge 6 -R o/rr --squash"
        close = ("issue", "close", "1", "-R", "o/rr", "--comment", "a#b")
        merge = ("pr", "merge", "6", "-R", "o/rr", "--squash")
        self.assertEqual(ct.closes_and_merges(command), 2)
        self.assertEqual(ct.targets(command), [("o/rr", 1, "issue", close), ("o/rr", 6, "pr", merge)])
        os.environ["LANE"] = "1"
        self.assertIsNone(batch_gate._unmintable(command))
        self.assertEqual(self.run_gate("ask", command=command), "ask")
        self.assertTrue(ct.spend("o/rr", 6, "pr", merge, root=self.root))

    def test_tc11b_a_repeated_key_after_a_hash_word_mints_once_per_command(self):
        # harmonic-forge#1840: both readings see bash's two commands of one key
        # (bash: `...[--subject][a#b]` then `...[--admin][--merge]`; `...[--comment][a#b]`
        # then `...[--reason][not_planned]`), so the count agrees and each mints.
        import batch_gate
        os.environ["LANE"] = "1"
        for command, kind, number, words in (
                ("gh pr merge 6 -R o/rr --subject a#b; gh pr merge 6 -R o/rr --admin --merge", "pr", 6,
                 (("pr", "merge", "6", "-R", "o/rr", "--subject", "a#b"),
                  ("pr", "merge", "6", "-R", "o/rr", "--admin", "--merge"))),
                ("gh issue close 1 -R o/rr --comment a#b; gh issue close 1 -R o/rr --reason not_planned",
                 "issue", 1,
                 (("issue", "close", "1", "-R", "o/rr", "--comment", "a#b"),
                  ("issue", "close", "1", "-R", "o/rr", "--reason", "not_planned")))):
            with self.subTest(command=command):
                self.assertEqual(ct.closes_and_merges(command), 2)
                self.assertEqual(ct.targets(command), [("o/rr", number, kind, w) for w in words])
                self.assertIsNone(batch_gate._unmintable(command))

    def test_pass1_k10_two_same_key_merges_each_match_their_own_segment(self):
        # harmonic-forge#1840: bash reads two merges of 6 (`--subject a#b`, then
        # `--subject a`); both readings agree, each target's words equal exactly
        # one shlex segment's, and each segment is matched once.
        import batch_gate
        command = "gh pr merge 6 -R o/rr --subject a#b; gh pr merge 6 -R o/rr --subject a"
        self.assertEqual(ct.closes_and_merges(command), 2)
        self.assertEqual(ct.targets(command), [
            ("o/rr", 6, "pr", ("pr", "merge", "6", "-R", "o/rr", "--subject", "a#b")),
            ("o/rr", 6, "pr", ("pr", "merge", "6", "-R", "o/rr", "--subject", "a"))])
        os.environ["LANE"] = "1"
        self.assertIsNone(batch_gate._unmintable(command))

    def test_pass1_s1_a_nested_shell_decoy_the_hook_unwraps_mints_nothing(self):
        # Preclose pass 1, survivor 1: the shlex reading unwraps the nested shell
        # and binds its merge of 6 once; plain_words keeps it as one word and
        # binds the hidden `--admin --merge` of 6 once. Equal counts, so only the
        # unwrap disagreement can refuse it.
        import batch_gate
        os.environ["LANE"] = "1"
        for command in ("PATH=/x /usr/bin/bash -c 'gh pr merge 6 -R o/rr --squash'#; "
                        "gh pr merge 6 -R o/rr --admin --merge",
                        "true || bash -c 'gh pr merge 6 -R o/r --squash --subject=s'x#y; "
                        "gh pr merge 6 -R o/r --admin --merge"):
            with self.subTest(command=command):
                self.assertEqual(ct.targets(command), [])
                self.assertEqual(batch_gate._unmintable(command), batch_gate.DENY_UNMINTABLE)
                self.assertEqual(self.run_gate("ask", command=command), "deny")
                self.assertEqual(list(self.root.iterdir()), [])

    def test_pass2_s2_the_unwrap_guard_alone_refuses_a_hidden_hash_tail(self):
        # Preclose pass 2, survivor 2 (cross-family): the shlex reading unwraps
        # the nested shell and binds `--comment done`; plain_words binds the
        # hidden `--comment done#now`, which the Q21 final-word #-tail tolerance
        # admits. Only the unwrap guard refuses it.
        command = ("PATH=/x bash -c 'gh issue close 7 -R o/rr --comment done'#; "
                   "gh issue close 7 -R o/rr --comment done#now")
        self.assertEqual(ct.targets(command), [])

    def test_pass2_s3_a_bang_inside_double_quotes_refuses(self):
        # Preclose pass 2, survivor 3 (cross-family): with `set -H` in the same
        # command bash expands `"!!"`, so `!` inside double quotes refuses.
        for command in ('gh issue close 7 -R o/rr --comment "!!"',
                        'gh issue close 7 -R o/rr --comment "x!y"',
                        'set -o history; set -H; gh issue close 7 -R o/rr --comment "!!"'):
            with self.subTest(command=command):
                self.assertIsNone(ct.plain_words(command))
                self.assertEqual(ct.targets(command), [])

    def test_pass1_s3_a_zero_padded_number_mints_as_gh_reads_it(self):
        # Preclose pass 1, survivor 3: classify binds '007', gh reads #7; the
        # bound count is keyed by the normalized number, so it mints as on main.
        command = "gh issue close 007 -R o/rr"
        argv = ("issue", "close", "007", "-R", "o/rr")
        self.assertEqual(ct.targets(command), [("o/rr", 7, "issue", argv)])
        os.environ["LANE"] = "1"
        self.assertEqual(self.run_gate("ask", command=command), "ask")
        self.assertEqual([p.name.rsplit("_", 1)[0] for p in self.root.iterdir()], ["o__rr_7_issue"])

    def test_pass1_s2_a_word_after_a_mid_word_hash_mints_bashs_argv(self):
        # harmonic-forge#1840: the shlex reading now keeps `fix-issue#12` and
        # `-d`, as bash does (`...[-t][fix-issue#12][-d]`), so the ask sees `-d`
        # and the words agree exactly.
        import batch_gate
        command = "gh pr merge 6 -R o/rr --squash -t fix-issue#12 -d"
        argv = ("pr", "merge", "6", "-R", "o/rr", "--squash", "-t", "fix-issue#12", "-d")
        self.assertEqual(ct.targets(command), [("o/rr", 6, "pr", argv)])
        os.environ["LANE"] = "1"
        self.assertIsNone(batch_gate._unmintable(command))
        self.assertEqual(self.run_gate("ask", command=command), "ask")
        self.assertEqual([p.name.rsplit("_", 1)[0] for p in self.root.iterdir()], ["o__rr_6_pr"])

    def test_pass1_s2_a_hash_in_the_final_word_mints_bashs_argv(self):
        # harmonic-forge#1840: both readings keep `done#now` (bash:
        # `...[--comment][done#now]`), so the words are equal, with no tail allowance.
        command = "gh issue close 7 -R o/rr --comment done#now"
        argv = ("issue", "close", "7", "-R", "o/rr", "--comment", "done#now")
        self.assertEqual(ct.targets(command), [("o/rr", 7, "issue", argv)])
        os.environ["LANE"] = "1"
        self.assertEqual(self.run_gate("ask", command=command), "ask")
        self.assertEqual([p.name.rsplit("_", 1)[0] for p in self.root.iterdir()], ["o__rr_7_issue"])


class MergeRetypeReadsGhArgv(unittest.TestCase):
    """TC3 (AC3): the merge retype keeps the method a short-flag cluster sets."""

    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self._tmp.cleanup)

    def retype(self, *flags):
        import close_gate
        import gh_argv
        target = gh_argv.Target(REPO, "7", "pr", False, ("gh", "pr", "merge", "7"))
        argv = ["pr", "merge", "7", "-R", REPO, *flags]
        with mock.patch.dict(os.environ, {"HF_CONSENT_DIR": self._tmp.name}):
            return close_gate._consent_verdict(target, argv, {"LANE": "1"})

    def test_tc3_a_cluster_keeps_its_method(self):
        head = "f" * 40
        for flags, want in ((("-sd",), "--squash"), (("-ds",), "--squash"),
                            (("-dm",), "--merge"), (("-rd",), "--rebase"),
                            (("-sdt", "subj"), "--squash")):
            with self.subTest(flags=flags):
                self.assertIn(f"`gh pr merge 7 -R {REPO} {want}`", self.retype(*flags))
        out = self.retype("--squash", "--squash=false", "-m")
        self.assertIn(f"`gh pr merge 7 -R {REPO} --merge`", out)
        self.assertNotIn("--squash", out)
        self.assertIn(f"`gh pr merge 7 -R {REPO} --squash --match-head-commit {head}`",
                      self.retype("-sd", "--match-head-commit", head))


class PlainWordsGrammar(unittest.TestCase):
    """TC8: every printable character outside the grammar refuses."""

    def test_tc8_characters_outside_the_grammar_refuse(self):
        import string
        admitted = ct.PLAIN | set("'\" \t;&|\n")
        for ch in string.printable:
            if ch in admitted or ch == "#":
                continue
            with self.subTest(ch=ch):
                self.assertIsNone(ct.plain_words(f"gh a{ch}b"))
        self.assertEqual(ct.plain_words("gh a#b"), [["gh", "a#b"]])
        self.assertIsNone(ct.plain_words("gh #b"))


#: TC6's bash oracle: every argument, NUL-terminated, then \1 per line.
_DUMP = "dump() { for a in \"$@\"; do printf '%s\\0' \"$a\"; done; printf '\\1'; }"
_FIXED = ["done#now", "x=~/y", '";"', '"&"', '"a&b"', "'it''s'", '""', "a''b", "\"a\"'b'c",
          "'a'#b", "#a", "{a,b}", "a*", '"a\\b"', '"a$b"', "done\\\nnow", '"fixed (see #3)?"']
_ALPHABET = "ab09_./:=@%+,-#'\" \t;&|$`\\~*?[]{}()<>!^\né"


class PlainWordsMatchBash(unittest.TestCase):
    """TC6 (AC4): wherever the grammar accepts a string, bash produces the same
    words; wherever the hook mints, the minted argv is bash's. Fails, never
    skips, without bash."""

    def test_tc6_plain_words_equal_bashs_words(self):
        import random
        import subprocess
        _hermetic(self)
        rng = random.Random(1814)
        corpus = list(_FIXED) + ["".join(rng.choice(_ALPHABET) for _ in range(rng.randint(1, 14)))
                                 for _ in range(50000)]
        prefix = ["issue", "close", "12", "-R", REPO, "--comment"]
        accepted: list[tuple[str, list[str]]] = []
        for s in corpus:
            parsed = ct.plain_words(f"dump {s} END")
            if parsed and len(parsed) == 1 and parsed[0][0] == "dump" and parsed[0][-1] == "END":
                accepted.append((s, parsed[0][1:-1]))
        script = _DUMP + "\n" + "".join(f"dump {' '.join(prefix)} {s}\n" for s, _ in accepted)
        # The script is read from stdin: one `-c` argument would exceed the
        # kernel's per-argument limit. bash parses it the same way, non-interactive.
        run = subprocess.run(["/usr/bin/env", "-i", "PATH=/usr/bin:/bin", "bash", "--norc", "--noprofile"],
                             input=script.encode("utf-8"), capture_output=True, check=False, timeout=120)
        self.assertEqual((run.returncode, run.stderr), (0, b""))
        lines = run.stdout.split(b"\x01")
        self.assertEqual(lines[-1], b"")
        self.assertEqual(len(lines) - 1, len(accepted))
        by_string: dict[str, list[str]] = {}
        minted = 0
        for (s, words), line in zip(accepted, lines):
            bash = [w.decode("utf-8", "surrogateescape") for w in line.split(b"\x00")[:-1]]
            self.assertEqual(bash, prefix + words, repr(s))
            by_string[s] = bash
            found = ct.targets(f"gh issue close 12 -R {REPO} --comment {s}")
            if found:
                minted += 1
                self.assertEqual([list(found[0][3])], [bash], repr(s))
        self.assertGreaterEqual(minted, 1000)
        self.assertEqual(by_string['";"'][-1], ";")
        self.assertEqual(by_string['"&"'][-1], "&")
        for s in ("done#now", "'it''s'", "a''b", '";"', '"&"'):
            self.assertTrue(ct.targets(f"gh issue close 12 -R {REPO} --comment {s}"), s)
        for s in ("x=~/y", "{a,b}", "a*", '"a\\b"', '"a$b"', "#a", "done\\\nnow"):
            self.assertEqual(ct.targets(f"gh issue close 12 -R {REPO} --comment {s}"), [], repr(s))


if __name__ == "__main__":
    unittest.main()
