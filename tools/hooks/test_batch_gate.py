#!/usr/bin/env python3
"""Tests for batch_gate.py (harmonic-forge#336, reforged design).

batch_gate.py is now the sole, full-time PreToolUse decision for `gh issue
close`/`gh pr merge` -- these tests exercise it through the real subprocess
stdin/stdout contract, plus the hook-order-independence proof against
block_irreversible_ops.py (which no longer touches these two command
classes at all, so there should be nothing left to reconcile -- these tests
confirm that)."""

from __future__ import annotations

import json
import os
import shlex
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

os.environ["HARMONIC_FORGE_TESTING"] = "1"  # the guards it starts never write the real refusal log

HOOK_DIR = Path(__file__).resolve().parent
GATE = HOOK_DIR / "batch_gate.py"
IRREVERSIBLE = HOOK_DIR / "block_irreversible_ops.py"
sys.path.insert(0, str(HOOK_DIR))
import batch_auth as ba

# F611/harmonic-forge#612: link_pr() requires a real TTY. This suite's own
# process (a test runner) has none either, and every direct `ba.link_pr(...)`
# call here simulates the operator's own already-authorized action, not an
# agent bypass -- same module-default pattern as test_batch_auth.py.
_isatty_patcher = mock.patch("os.isatty", return_value=True)


def setUpModule():
    _isatty_patcher.start()


def tearDownModule():
    _isatty_patcher.stop()



def _hook_env(tmp: str, lane: str | None) -> dict[str, str]:
    """The hook's env with no lane of the session running the suite, and a scratch
    consent store, so a run never reads or voids real tickets (harmonic-forge#1577)."""
    env = {k: v for k, v in os.environ.items()
           if k not in ("LANE", "GH_CONFIG_DIR", "LANE_AGENT")}  # harmonic-forge#2017
    env["HF_CONSENT_DIR"] = str(Path(tmp) / "consent")
    if lane is not None:
        env["LANE"] = lane
    return env

class BatchGateEndToEndTests(unittest.TestCase):
    def setUp(self):
        self.tmpdir = tempfile.TemporaryDirectory()
        self.state_path = Path(self.tmpdir.name) / "batch-authorized.json"

    def tearDown(self):
        self.tmpdir.cleanup()

    def _run(self, hook: Path, command: str, lane: str | None = None,
             agent_id: str | None = None, prelude: str = "", args: tuple[str, ...] = (),
             extra_env: dict[str, str] | None = None) -> tuple[int, str]:
        bootstrap = (
            f"import sys; sys.path.insert(0, {str(HOOK_DIR)!r})\n"
            f"{prelude}"
            f"from pathlib import Path\n"
            f"import batch_auth; batch_auth.STATE_PATH = Path({str(self.state_path)!r})\n"
            # harmonic-forge#1178: the merge-time CI read, faked green offline.
            f"batch_auth.merge_ci_state = lambda repo, number, run=None: ('green', 'faked', 'ffffffffffffffffffffffffffffffffffffffff')\n"
            f"import runpy; runpy.run_path({str(hook)!r}, run_name='__main__')\n"
        )
        payload = {"tool_name": "Bash", "tool_input": {"command": command}}
        if agent_id is not None:
            payload["agent_id"] = agent_id
        env = _hook_env(self.tmpdir.name, lane)
        env.update(extra_env or {})
        proc = subprocess.run(
            [sys.executable, "-c", bootstrap, *args],
            input=json.dumps(payload),
            capture_output=True,
            text=True,
            env=env,
        )
        return proc.returncode, proc.stdout

    # --- harmonic-forge#2017: under Codex, every ask is a deny ---

    def _tickets(self) -> list[Path]:
        store = Path(self.tmpdir.name) / "consent"
        return [p for p in store.rglob("*") if p.is_file()] if store.exists() else []

    def test_codex_flag_denies_an_unbatched_close_and_mints_no_ticket(self):
        command = "gh issue close 12 -R vitalharmony/hrse"
        # Positive control: without Codex the same lane close asks and mints a ticket.
        _rc, out = self._run(GATE, command, lane="2", extra_env={"LANE_AGENT": "claude"})
        self.assertEqual(json.loads(out)["hookSpecificOutput"]["permissionDecision"], "ask")
        self.assertTrue(self._tickets(), "control minted no ticket: the check below is vacuous")
        for ticket in self._tickets():
            ticket.unlink()
        _rc, out = self._run(GATE, command, lane="2", args=("--codex",))
        hook = json.loads(out)["hookSpecificOutput"]
        self.assertEqual(hook["permissionDecision"], "deny")
        self.assertIn("harmonic-forge#2017", hook["permissionDecisionReason"])
        self.assertEqual(self._tickets(), [])

    def test_lane_agent_codex_without_the_flag_denies(self):
        _rc, out = self._run(GATE, "gh issue close 12 -R vitalharmony/hrse",
                             extra_env={"LANE_AGENT": "codex"})
        hook = json.loads(out)["hookSpecificOutput"]
        self.assertEqual(hook["permissionDecision"], "deny")
        self.assertIn("harmonic-forge#2017", hook["permissionDecisionReason"])

    def test_neither_codex_signal_still_asks(self):
        _rc, out = self._run(GATE, "gh issue close 12 -R vitalharmony/hrse",
                             extra_env={"LANE_AGENT": "claude"})
        self.assertEqual(json.loads(out)["hookSpecificOutput"]["permissionDecision"], "ask")

    def test_codex_flag_keeps_a_batch_authorized_merge_allowed(self):
        ba.authorize(["H395"], state_path=self.state_path)
        ba.link_pr("H395", "vitalharmony/hrse", 395, state_path=self.state_path)
        _rc, out = self._run(
            GATE, "gh pr merge 395 --match-head-commit ffffffffffffffffffffffffffffffffffffffff "
                  "--repo vitalharmony/hrse", args=("--codex",))
        self.assertEqual(json.loads(out)["hookSpecificOutput"]["permissionDecision"], "allow")

    def test_codex_flag_denies_the_overlay_refusal_ask(self):
        prelude = (
            f"sys.path.insert(0, {str(HOOK_DIR.parent / 'onboard')!r})\n"
            "import batch_auth, manifest_overlay\n"
            "def _refused(command): raise manifest_overlay.OverlayReadRefused('probe')\n"
            "batch_auth.decide = _refused\n")
        command = "gh issue close 12 -R vitalharmony/hrse"
        home = Path(self.tmpdir.name)
        _rc, out = self._run(GATE, command, prelude=prelude,
                             extra_env={"LANE_AGENT": "claude", "HOME": str(home)})
        control = json.loads(out)["hookSpecificOutput"]
        # harmonic-forge#1782: this handler sits outside the function that read the payload.
        row = json.loads((home / ".claude/state/refusals/refusals.jsonl").read_text(encoding="utf-8"))
        self.assertEqual((row["guard"], row["tool"]), ("batch_gate", "Bash"))
        self.assertEqual(control["permissionDecision"], "ask")
        self.assertIn("harmonic-forge#1663", control["permissionDecisionReason"])
        _rc, out = self._run(GATE, command, prelude=prelude, args=("--codex",))
        hook = json.loads(out)["hookSpecificOutput"]
        self.assertEqual(hook["permissionDecision"], "deny")
        self.assertIn("harmonic-forge#1663", hook["permissionDecisionReason"])
        self.assertIn("harmonic-forge#2017", hook["permissionDecisionReason"])

    def test_codex_deny_carries_one_operator_note_for_every_ask_kind(self):
        """harmonic-forge#2017 sticky-wicket PATCH: every Codex deny ends with the
        one operator note, and no deny offers "BATCHes it". Each reason a grant
        cures already names its own remedy (`_diagnose`'s `BATCH <KEY>`, the
        expired grant's "Re-issue BATCH"), so the note adds none."""
        note = (" (Codex does not prompt on a hook's ask, harmonic-forge#2017: the operator "
                "runs this command.)")
        no_derivation = "import batch_auth\nbatch_auth._derived_merge_match = lambda *a: None\n"
        merge = "gh pr merge 42 --repo vitalharmony/hrse"

        def unlinked():
            ba.authorize(["H9"], actions=["gh pr merge"], state_path=self.state_path)

        def expired():
            ba.authorize(["H9"], actions=["gh pr merge"], ttl_hours=-1, state_path=self.state_path)
            ba.link_pr("H9", "vitalharmony/hrse", 42, state_path=self.state_path)

        cases = (  # kind, command, grant setup, marker of that ask kind
            ("close", "gh issue close 12 -R vitalharmony/hrse", None, "harmonic-forge#612"),
            ("graphql", "gh api graphql -f query=@q.graphql", None,
             "GraphQL mutation is protected"),
            ("undecided", "gh -R vitalharmony/hrse pr merge 5", None, "Cannot prove"),
            ("no-grant merge", merge, None, "No live authorization has a merge target"),
            ("unlinked merge", merge, unlinked, "is not linked to any authorization."),
            ("expired-grant merge", merge, expired, "WAS authorized but EXPIRED"),
            ("compound merge and close",
             "gh pr merge 7 --repo o/r --squash && gh issue close 5 --repo o/r", None,
             "No live authorization has a merge target"),
            ("hostile quoted-argv close",
             "gh 'x is not linked to any authorization.' issue close 5 -R o/r", None,
             "Cannot prove"),
        )
        for kind, command, setup, marker in cases:
            with self.subTest(kind=kind):
                self.state_path.unlink(missing_ok=True)
                if setup:
                    setup()
                _rc, out = self._run(GATE, command, prelude=no_derivation, args=("--codex",))
                hook = json.loads(out)["hookSpecificOutput"]
                reason = hook["permissionDecisionReason"]
                self.assertEqual(hook["permissionDecision"], "deny")
                self.assertIn(marker, reason)  # the ask kind this row claims
                self.assertTrue(reason.endswith(note), reason)
                self.assertNotIn("BATCHes", reason)
                if kind == "no-grant merge":  # _diagnose's own remedy reaches the operator
                    self.assertIn("BATCH <KEY>", reason)

    def test_forge_codex_registration_passes_the_codex_flag(self):
        config = json.loads((HOOK_DIR.parents[1] / ".codex" / "hooks.json").read_text())
        found = [(block.get("matcher"), hook.get("command", ""))
                 for block in config["hooks"]["PreToolUse"]
                 for hook in block.get("hooks", []) if "batch_gate.py" in hook.get("command", "")]
        self.assertEqual(len(found), 1, found)
        self.assertEqual(found[0][0], "^Bash$")  # harmonic-forge#2022
        self.assertEqual(shlex.split(found[0][1])[-1], "--codex")

    def test_forge_claude_registration_runs_batch_gate_on_bash(self):
        """harmonic-forge#2022: a Bash gate that allows on `ValueError` relies on
        batch_gate deciding the same command."""
        config = json.loads((HOOK_DIR.parents[1] / ".claude" / "settings.json").read_text())
        found = [block.get("matcher") for block in config["hooks"]["PreToolUse"]
                 for hook in block.get("hooks", []) if "batch_gate.py" in hook.get("command", "")]
        self.assertEqual(found, ["Bash"])

    # --- harmonic-forge#2022: a nested `-c` payload that does not parse ---

    UNREADABLE = "bash -c 'gh pr merge 5 --squash; echo \"x'"
    UNREADABLE_NO_GH = "bash -c 'echo \"x'"

    def _hook(self, command: str, **kwargs) -> dict:
        _rc, out = self._run(GATE, command, **kwargs)
        self.assertTrue(out.strip(), "the hook made no decision")
        return json.loads(out)["hookSpecificOutput"]

    def test_unreadable_payload_asks_outside_lane(self):
        # Control: the readable payload already asks, so the harness reads a decision.
        self.assertEqual(self._hook("bash -c 'gh pr merge 5 --squash'")["permissionDecision"], "ask")
        hook = self._hook(self.UNREADABLE)
        self.assertEqual(hook["permissionDecision"], "ask")
        self.assertIn(ba.ASK_UNREADABLE_PAYLOAD, hook["permissionDecisionReason"])

    def test_unreadable_payload_denies_in_lane(self):
        hook = self._hook(self.UNREADABLE, lane="1")
        self.assertEqual(hook["permissionDecision"], "deny")
        self.assertIn("literal values", hook["permissionDecisionReason"])

    def test_gh_free_unreadable_payload_denies_in_lane(self):
        hook = self._hook(self.UNREADABLE_NO_GH, lane="1")
        self.assertEqual(hook["permissionDecision"], "deny")
        self.assertIn("literal values", hook["permissionDecisionReason"])

    def test_gh_free_unreadable_payload_denies_in_subagent(self):
        hook = self._hook(self.UNREADABLE_NO_GH, agent_id="x")
        self.assertEqual(hook["permissionDecision"], "deny")
        self.assertIn("A subagent never closes", hook["permissionDecisionReason"])

    def test_unreadable_payload_denies_in_codex(self):
        hook = self._hook(self.UNREADABLE, args=("--codex",))
        self.assertEqual(hook["permissionDecision"], "deny")
        self.assertIn(ba.ASK_UNREADABLE_PAYLOAD, hook["permissionDecisionReason"])

    def test_a_covered_authorized_command_emits_allow(self):
        """harmonic-forge#612: converted to `gh pr merge` -- `gh issue close`
        can never emit `allow` any more (see `test_batch_auth.py`'s own
        dedicated coverage of that fixed behavior)."""
        ba.authorize(["H395"], state_path=self.state_path)
        ba.link_pr("H395", "vitalharmony/hrse", 395, state_path=self.state_path)
        _rc, out = self._run(GATE, "gh pr merge 395 --match-head-commit ffffffffffffffffffffffffffffffffffffffff --repo vitalharmony/hrse")
        decision = json.loads(out)["hookSpecificOutput"]["permissionDecision"]
        self.assertEqual(decision, "allow")

    def test_a_covered_unauthorized_command_emits_ask(self):
        _rc, out = self._run(
            GATE, "gh api repos/vitalharmony/hrse/issues/395 -X PATCH -f state=closed"
        )
        decision = json.loads(out)["hookSpecificOutput"]["permissionDecision"]
        self.assertEqual(decision, "ask")

    def test_in_a_lane_an_unmintable_close_is_denied_not_asked(self):
        """harmonic-forge#1577 reforge pass 2, survivor 2: in a lane, a close the
        hook cannot mint a ticket for is denied, so the operator is never asked to
        approve a call the shim would refuse; the literal spelling still asks."""
        for command in ("gh issue close 12 -R vitalharmony/hrse 2>&1",
                        "gh issue close 12 -R vitalharmony/hrse; "
                        "gh pr merge 7 -R vitalharmony/hrse --match-head-commit `git rev-parse HEAD`",
                        "gh issue close $N -R vitalharmony/hrse",
                        "gh api repos/vitalharmony/hrse/issues/395 -X PATCH -f state=closed"):
            with self.subTest(command=command):
                _rc, out = self._run(GATE, command, lane="1")
                hook = json.loads(out)["hookSpecificOutput"]
                self.assertEqual(hook["permissionDecision"], "deny")
                self.assertIn("literal values", hook["permissionDecisionReason"])
        _rc, out = self._run(GATE, "gh issue close 12 -R vitalharmony/hrse", lane="1")
        self.assertEqual(json.loads(out)["hookSpecificOutput"]["permissionDecision"], "ask")

    def test_in_a_lane_a_close_with_a_gh_word_in_its_comment_stays_denied(self):
        """harmonic-forge#328 S2 (Q36): `gh_segment`'s by-command-word opt-in is
        for the status-claim readers only; the consent chain reads strict, so a
        gh word in the close comment keeps the close unmintable and denied.
        Loosening it would be an R-0371 authorization no issue asks for."""
        _rc, out = self._run(GATE, 'gh issue close 5 -R vitalharmony/harmonic-forge -c "fixed in the gh hook"',
                             lane="1")
        hook = json.loads(out)["hookSpecificOutput"]
        self.assertEqual(hook["permissionDecision"], "deny")
        self.assertIn("literal values", hook["permissionDecisionReason"])

    def test_in_a_lane_a_ticket_that_cannot_be_written_denies(self):
        """Post-verdict check, survivor 1: a mint that fails leaves the shim
        nothing to spend, so a lane is denied instead of asked; outside a lane
        the decision stands."""
        blocked = Path(self.tmpdir.name) / "consent"
        blocked.write_text("a file where the consent directory should be")
        _rc, out = self._run(GATE, "gh issue close 12 -R vitalharmony/hrse", lane="1")
        self.assertEqual(json.loads(out)["hookSpecificOutput"]["permissionDecision"], "deny")
        _rc, out = self._run(GATE, "gh issue close 12 -R vitalharmony/hrse")
        self.assertEqual(json.loads(out)["hookSpecificOutput"]["permissionDecision"], "ask")

    def _subagent_hook(self, command: str) -> dict:
        _rc, out = self._run(GATE, command, agent_id="sub1")
        return json.loads(out)["hookSpecificOutput"]

    def test_a_subagent_redirected_read_names_the_redirect(self):
        """harmonic-forge#1846 test (iii): scenario 3, a subagent's redirected
        `gh api` reads, gets the #1712 text; the decision stays deny."""
        command = ("gh api repos/vitalharmony/harmonic-forge/issues/comments/7635699439 "
                   "--jq .body > /tmp/x/h.md; "
                   "gh api repos/vitalharmony/harmonic-forge/issues/1843 --jq .body > /tmp/x/i.md")
        hook = self._subagent_hook(command)
        self.assertEqual(hook["permissionDecision"], "deny")
        self.assertIn("| tee <path>", hook["permissionDecisionReason"])
        self.assertNotIn("A subagent never closes", hook["permissionDecisionReason"])

    def test_a_subagent_close_keeps_the_subagent_text(self):
        """harmonic-forge#1846 test (iv): a real close from a subagent keeps DENY_SUBAGENT."""
        hook = self._subagent_hook("gh issue close 5 -R o/r")
        self.assertEqual(hook["permissionDecision"], "deny")
        self.assertIn("A subagent never closes", hook["permissionDecisionReason"])
        self.assertNotIn("| tee <path>", hook["permissionDecisionReason"])

    def test_a_subagent_wrapped_close_beside_a_redirected_read_keeps_the_subagent_text(self):
        """Pass-1 survivors 1, 3, 4 (sticky-wicket PATCH): a wrapped or `gh/`
        close chained with a redirected read keeps DENY_SUBAGENT."""
        read = "gh api repos/o/r/issues/5 --jq .body > /tmp/b.md"
        for command in (f"{read} && sudo gh pr merge 5 -R o/r",
                        f"gh/ issue close 5 -R o/r && git diff > /tmp/a.patch && {read}"):
            with self.subTest(command=command):
                hook = self._subagent_hook(command)
                self.assertEqual(hook["permissionDecision"], "deny")
                self.assertIn("A subagent never closes", hook["permissionDecisionReason"])

    def test_a_subagent_read_beside_any_other_gh_call_keeps_the_subagent_text(self):
        """Re-scope AC2 (Q12 b): the redirect text only when batch_auth's segment
        readers can deny nothing but the reads. A decided `gh` segment (pass-2
        survivors 4 and 5's graphql mutation, a plain `gh issue view`), a
        no-`>` wrapped close, and a `git` form that runs a program all keep
        DENY_SUBAGENT."""
        read = "gh api repos/o/r/issues/5 --jq .body > /tmp/b.md"
        for command in (f"{read}; gh api graphql -f query='mutation{{updateIssue(input:{{}}){{issue{{id}}}}}}'",
                        f"{read}; gh issue view 5 -R o/r",
                        f"{read} && xargs gh pr merge 5 -R o/r",
                        f"{read}; find . -exec gh issue close 5 -R o/r ';'",
                        f"git rebase --exec 'gh pr merge 5 -R o/r' main && {read}",
                        f"git -c alias.x='!gh issue close 5 -R o/r' x && {read}",
                        f"mkdir -p /tmp/x && {read}"):
            with self.subTest(command=command):
                hook = self._subagent_hook(command)
                self.assertEqual(hook["permissionDecision"], "deny")
                self.assertIn("A subagent never closes", hook["permissionDecisionReason"])

    def test_a_subagent_graphql_get_read_keeps_the_subagent_text(self):
        """Re-scope AC2, pitch change 3: a single redirected `gh api graphql`
        GET passes condition 5, but batch_auth denies it as a GraphQL
        mutation, so the strict form refuses a read holding `graphql`."""
        hook = self._subagent_hook(
            "gh api graphql -X GET -f query='mutation{closeIssue(input:{issueId:\"x\"}){issue{id}}}' > /tmp/f")
        self.assertEqual(hook["permissionDecision"], "deny")
        self.assertIn("A subagent never closes", hook["permissionDecisionReason"])

    def test_a_subagent_read_beside_allowlisted_redirects_names_the_redirect(self):
        """Re-scope AC2: allowlisted segments (literal echo/cat/wc, git diff|log|
        show|status) with their own `>` keep the redirect text in a subagent."""
        read = "gh api repos/o/r/issues/5 --jq .body > /tmp/b.md"
        for command in (f"echo night > /tmp/a.txt; {read}",
                        f"git diff > /tmp/gh.patch && {read} && wc -c /tmp/b.md"):
            with self.subTest(command=command):
                hook = self._subagent_hook(command)
                self.assertEqual(hook["permissionDecision"], "deny")
                self.assertIn("| tee <path>", hook["permissionDecisionReason"])

    def test_a_subagent_read_beside_git_status_names_the_redirect(self):
        """Reforge pass-1 survivor 1 (issuecomment-7665597574): `git status` is
        pinned in the git allowlist in the subagent text too."""
        hook = self._subagent_hook("git status > /tmp/s.txt && "
                                   "gh api repos/o/r/issues/5 --jq .body > /tmp/b.md")
        self.assertEqual(hook["permissionDecision"], "deny")
        self.assertIn("| tee <path>", hook["permissionDecisionReason"])
        self.assertNotIn("A subagent never closes", hook["permissionDecisionReason"])

    def test_a_subagent_read_beside_a_git_program_option_keeps_the_subagent_text(self):
        """Reforge pass-1 survivor 3 (issuecomment-7665597574): a git segment
        carrying `--ext-diff` or `--textconv` is not allowlisted."""
        read = "gh api repos/o/r/issues/5 --jq .body > /tmp/b.md"
        for command in (f"git diff --ext-diff > /tmp/a; {read}",
                        f"git log -p --textconv > /tmp/a && {read}"):
            with self.subTest(command=command):
                hook = self._subagent_hook(command)
                self.assertEqual(hook["permissionDecision"], "deny")
                self.assertIn("A subagent never closes", hook["permissionDecisionReason"])
                self.assertNotIn("| tee <path>", hook["permissionDecisionReason"])

    def test_a_subagent_whose_redirect_predicate_raises_keeps_the_subagent_text(self):
        """Reforge pass-1 survivor 2 (issuecomment-7665597574): when the subagent
        branch's predicate raises, the `except BaseException` fallback is
        DENY_SUBAGENT, never REDIRECT_DENY; the decision stays deny."""
        # F1846 sticky-wicket PATCH (issuecomment-7665903762): a BaseException
        # subclass too, the shape of a refused overlay read, so narrowing the
        # clause to `except Exception` fails this test.
        for raised in ("RuntimeError('predicate fault')",
                       "type('OverlayReadRefused', (BaseException,), {})('refused')"):
            with self.subTest(raised=raised):
                stub = ("import types\n"
                        "stub = types.ModuleType('block_missing_preclose_inspection')\n"
                        "stub.REDIRECT_DENY = 'STUB redirect text | tee <path>'\n"
                        f"def _raise(command, reads_only=False): raise {raised}\n"
                        "stub._redirect_only_unprovable = _raise\n"
                        "sys.modules['block_missing_preclose_inspection'] = stub\n")
                _rc, out = self._run(GATE, "gh api repos/o/r/issues/5 --jq .body > /tmp/b.md",
                                     agent_id="sub1", prelude=stub)
                hook = json.loads(out)["hookSpecificOutput"]
                self.assertEqual(hook["permissionDecision"], "deny")
                self.assertIn("A subagent never closes", hook["permissionDecisionReason"])
                self.assertNotIn("| tee <path>", hook["permissionDecisionReason"])

    def test_an_uncovered_command_is_silent(self):
        _rc, out = self._run(GATE, "git clean -fd")
        self.assertEqual(out.strip(), "")

    def test_a_non_bash_tool_is_silent(self):
        payload = {"tool_name": "Read", "tool_input": {"file_path": "/etc/passwd"}}
        proc = subprocess.run(
            [sys.executable, str(GATE)], input=json.dumps(payload),
            capture_output=True, text=True,
        )
        self.assertEqual(proc.stdout.strip(), "")

    def test_malformed_stdin_is_silent(self):
        proc = subprocess.run(
            [sys.executable, str(GATE)], input="not json",
            capture_output=True, text=True,
        )
        self.assertEqual(proc.returncode, 0)
        self.assertEqual(proc.stdout.strip(), "")


class HookOrderIndependenceTests(unittest.TestCase):
    """Now that block_irreversible_ops.py no longer decides
    gh issue close/gh pr merge at all, there is nothing for it to
    contribute for these two classes -- these tests confirm it stays
    silent regardless of execution order, and that batch_gate.py alone
    determines the outcome."""

    def setUp(self):
        self.tmpdir = tempfile.TemporaryDirectory()
        self.state_path = Path(self.tmpdir.name) / "batch-authorized.json"
        ba.authorize(["H395"], state_path=self.state_path)
        ba.link_pr("H395", "vitalharmony/hrse", 395, state_path=self.state_path)
        self.command = "gh pr merge 395 --match-head-commit ffffffffffffffffffffffffffffffffffffffff --repo vitalharmony/hrse"

    def tearDown(self):
        self.tmpdir.cleanup()

    def _run(self, hook: Path, command: str, lane: str | None = None) -> tuple[int, str]:
        bootstrap = (
            f"import sys; sys.path.insert(0, {str(HOOK_DIR)!r})\n"
            f"from pathlib import Path\n"
            f"import batch_auth; batch_auth.STATE_PATH = Path({str(self.state_path)!r})\n"
            # harmonic-forge#1178: the merge-time CI read, faked green offline.
            f"batch_auth.merge_ci_state = lambda repo, number, run=None: ('green', 'faked', 'ffffffffffffffffffffffffffffffffffffffff')\n"
            f"import runpy; runpy.run_path({str(hook)!r}, run_name='__main__')\n"
        )
        payload = {"tool_name": "Bash", "tool_input": {"command": command}}
        proc = subprocess.run(
            [sys.executable, "-c", bootstrap],
            input=json.dumps(payload),
            capture_output=True,
            text=True,
            env=_hook_env(self.tmpdir.name, lane),
        )
        return proc.returncode, proc.stdout

    def test_gate_then_irreversible(self):
        _rc1, out_gate = self._run(GATE, self.command)
        _rc2, out_irreversible = self._run(IRREVERSIBLE, self.command)
        gate_decision = json.loads(out_gate)["hookSpecificOutput"]["permissionDecision"]
        self.assertEqual(gate_decision, "allow")
        # block_irreversible_ops.py no longer has an opinion on issue close at all.
        self.assertEqual(out_irreversible.strip(), "")

    def test_irreversible_then_gate(self):
        _rc1, out_irreversible = self._run(IRREVERSIBLE, self.command)
        _rc2, out_gate = self._run(GATE, self.command)
        self.assertEqual(out_irreversible.strip(), "")
        gate_decision = json.loads(out_gate)["hookSpecificOutput"]["permissionDecision"]
        self.assertEqual(gate_decision, "allow")

    def test_git_clean_still_asks_under_an_unrelated_live_authorization(self):
        """Never a BATCH target -- an unrelated live authorization must not
        leak into it. This is entirely block_irreversible_ops.py's own
        remaining responsibility; batch_gate.py stays silent for it."""
        _rc_g, out_gate = self._run(GATE, "git clean -fd")
        _rc_i, out_irreversible = self._run(IRREVERSIBLE, "git clean -fd")
        self.assertEqual(out_gate.strip(), "")
        decision = json.loads(out_irreversible)["hookSpecificOutput"]["permissionDecision"]
        self.assertEqual(decision, "ask")


if __name__ == "__main__":
    unittest.main()
