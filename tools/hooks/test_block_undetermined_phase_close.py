#!/usr/bin/env python3
"""Tests for block_undetermined_phase_close.py (harmonic-forge#642 slice 1).

Modeled on test_block_missing_preclose_inspection.py's shape: parse tests
against the module's own classify_* wrappers, decision tests via mocked
gh-backed helpers, and a keyword-regex parity pin against
`tools/gh/block_closing_keywords.py`.
"""
import contextlib
import io
import json
import os
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parent))
sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "gh"))

import block_undetermined_phase_close as hook  # noqa: E402

HOOK = Path(__file__).resolve().parent / "block_undetermined_phase_close.py"
REPO = "vitalharmony/hrse"


def bash(command: str) -> dict:
    return {"tool_name": "Bash", "tool_input": {"command": command}}


def run_hook(payload: dict) -> dict:
    result = subprocess.run(
        [sys.executable, str(HOOK)], input=json.dumps(payload),
        capture_output=True, text=True, timeout=30,
    )
    assert result.returncode == 0, result.stderr
    return json.loads(result.stdout or "{}")


def denied(payload: dict) -> bool:
    return (payload.get("hookSpecificOutput") or {}).get(
        "permissionDecision") == "deny"


class KeywordRegexParityTests(unittest.TestCase):
    def test_byte_identical_to_block_closing_keywords(self) -> None:
        import block_closing_keywords as canonical  # noqa: PLC0415

        self.assertEqual(hook.CLOSING_KEYWORD.pattern, canonical.CLOSING_KEYWORD.pattern)
        self.assertEqual(hook.CLOSING_KEYWORD.flags, canonical.CLOSING_KEYWORD.flags)


class ParseTests(unittest.TestCase):
    def test_issue_close_cli(self) -> None:
        self.assertEqual(
            hook.classify_issue_close_target(["gh", "issue", "close", "191",
                                               "--repo", REPO]),
            (REPO, "191"))

    def test_issue_close_repo_equals_is_ambiguous(self) -> None:
        # harmonic-forge#1339 operator ruling: no flag grammar; the `=` form is
        # not canonical, so it is AMBIGUOUS.
        import batch_auth  # noqa: PLC0415
        target = hook.classify_issue_close_target(["gh", "issue", "close", "191",
                                                    f"--repo={REPO}"])
        self.assertIs(target[0], batch_auth.AMBIGUOUS)

    def test_close_with_comment_is_ambiguous(self) -> None:
        # harmonic-forge#1339 operator ruling: no flag grammar, so a repo flag
        # outside the canonical form is AMBIGUOUS.
        import batch_auth  # noqa: PLC0415
        target = hook.classify_issue_close_target(["gh", "issue", "close", "5", "--repo",
                                                    "o/r", "--comment", "x"])
        self.assertIs(target[0], batch_auth.AMBIGUOUS)

    def test_repo_glued_inside_another_flags_value_is_ambiguous(self) -> None:
        import batch_auth  # noqa: PLC0415
        target = hook.classify_pr_merge_target("gh pr merge 7 --body -Rx --repo o/r".split())
        self.assertIs(target[0], batch_auth.AMBIGUOUS)

    def test_canonical_forms_still_resolve(self) -> None:
        self.assertEqual(
            hook.classify_pr_merge_target(
                "gh pr merge 7 --repo o/r --squash --match-head-commit abc".split()),
            ("o/r", "7"))
        self.assertEqual(
            hook.classify_issue_close_target(
                "gh api repos/o/r/issues/5 -X PATCH -f state=closed".split()),
            ("o/r", "5"))

    def test_differing_repo_flags_are_ambiguous(self) -> None:
        import batch_auth  # noqa: PLC0415
        target = hook.classify_issue_close_target("gh issue close 5 -R a/b --repo c/d".split())
        self.assertIs(target[0], batch_auth.AMBIGUOUS)
        # harmonic-forge#1497: a repo flag before the root is undecided, so this
        # hook sees no close; F1499's preclose hook denies it (D13 pin in
        # test_batch_auth's GhArgvAdoptionTests).
        self.assertIsNone(hook.classify_issue_close_target("gh -R a/b issue close 5 --repo c/d".split()))

    def test_issue_close_url_form(self) -> None:
        self.assertEqual(
            hook.classify_issue_close_target(
                ["gh", "issue", "close", f"https://github.com/{REPO}/issues/191"]),
            (REPO, "191"))

    def test_rest_patch_close(self) -> None:
        self.assertEqual(
            hook.classify_issue_close_target(
                ["gh", "api", "-X", "PATCH", f"repos/{REPO}/issues/191",
                 "-f", "state=closed"]),
            (REPO, "191"))

    def test_pr_merge_cli(self) -> None:
        self.assertEqual(
            hook.classify_pr_merge_target(["gh", "pr", "merge", "1813",
                                            "--repo", REPO, "--squash"]),
            (REPO, "1813"))

    def test_rest_put_merge(self) -> None:
        self.assertEqual(
            hook.classify_pr_merge_target(
                ["gh", "api", "-X", "PUT", f"repos/{REPO}/pulls/1813/merge"]),
            (REPO, "1813"))

    def test_unrelated_commands_have_no_target(self) -> None:
        for tokens in (["git", "status"], ["gh", "issue", "view", "191"],
                       ["gh", "pr", "view", "1813"]):
            with self.subTest(tokens=tokens):
                self.assertIsNone(hook.classify_issue_close_target(tokens))
                self.assertIsNone(hook.classify_pr_merge_target(tokens))


class ExemptionTests(unittest.TestCase):
    def test_reason_not_planned(self) -> None:
        self.assertTrue(hook.is_exempt_close(
            ["gh", "issue", "close", "191", "--reason", "not planned"]))

    def test_reason_duplicate(self) -> None:
        self.assertTrue(hook.is_exempt_close(
            ["gh", "issue", "close", "191", "-r", "duplicate"]))

    def test_reason_completed_not_exempt(self) -> None:
        self.assertFalse(hook.is_exempt_close(
            ["gh", "issue", "close", "191", "--reason", "completed"]))

    def test_duplicate_of_flag(self) -> None:
        self.assertTrue(hook.is_exempt_close(
            ["gh", "issue", "close", "191", "--duplicate-of", "42"]))

    def test_rest_state_reason_not_planned(self) -> None:
        self.assertTrue(hook.is_exempt_close(
            ["gh", "api", "-X", "PATCH", "repos/o/r/issues/191",
             "-f", "state_reason=not_planned"]))

    def test_no_reason_not_exempt(self) -> None:
        self.assertFalse(hook.is_exempt_close(
            ["gh", "issue", "close", "191"]))


class ClosingKeywordScanTests(unittest.TestCase):
    def test_bare_hash_resolves_to_this_repo(self) -> None:
        self.assertEqual(hook._closing_keyword_targets("Closes #191", REPO),
                          {"191"})

    def test_url_form(self) -> None:
        text = f"Closes https://github.com/{REPO}/issues/191"
        self.assertEqual(hook._closing_keyword_targets(text, REPO), {"191"})

    def test_cross_repo_reference_excluded(self) -> None:
        self.assertEqual(
            hook._closing_keyword_targets("Closes other/repo#191", REPO), set())

    def test_no_keyword_no_target(self) -> None:
        self.assertEqual(hook._closing_keyword_targets("see #191", REPO), set())


class DecisionTests(unittest.TestCase):
    CMD = f"gh issue close 191 --repo {REPO}"

    def _decide(self, command: str, labels: set[str] | None,
                repo: str | None = REPO,
                since: str | None = "2026-09-10T00:00:00Z",
                has_evidence: bool | None = True,
                has_blocker: bool | None = True,
                closed_issues=None) -> dict:
        if closed_issues is None:
            closed_issues = {"191"}
        with mock.patch.object(hook, "resolve_repo", return_value=repo), \
             mock.patch.object(hook, "labels_for", return_value=labels), \
             mock.patch.object(hook, "_latest_label_event_time", return_value=since), \
             mock.patch.object(hook, "_has_evidence_comment", return_value=has_evidence), \
             mock.patch.object(hook, "_has_open_blocker", return_value=has_blocker), \
             mock.patch.object(hook, "issues_closed_by_pr", return_value=closed_issues), \
             mock.patch("sys.stdin", mock.MagicMock()), \
             mock.patch("json.load", return_value=bash(command)), \
             mock.patch("builtins.print") as printed:
            hook.main()
        return json.loads(printed.call_args[0][0])

    def test_unrelated_issue_allowed(self) -> None:
        self.assertFalse(denied(self._decide(self.CMD, labels={"bug"})))

    def test_neither_label_denies(self) -> None:
        self.assertTrue(denied(self._decide(self.CMD, labels={"phase"})))

    def test_both_labels_deny(self) -> None:
        self.assertTrue(denied(self._decide(
            self.CMD, labels={"phase", "shipped", "shipped-inert"})))

    def test_shipped_with_evidence_allows(self) -> None:
        self.assertFalse(denied(self._decide(
            self.CMD, labels={"phase", "shipped"}, has_evidence=True)))

    def test_shipped_without_evidence_denies(self) -> None:
        self.assertTrue(denied(self._decide(
            self.CMD, labels={"phase", "shipped"}, has_evidence=False)))

    def test_shipped_inert_with_open_blocker_allows(self) -> None:
        self.assertFalse(denied(self._decide(
            self.CMD, labels={"epic", "shipped-inert"}, has_blocker=True)))

    def test_shipped_inert_without_open_blocker_denies(self) -> None:
        self.assertTrue(denied(self._decide(
            self.CMD, labels={"epic", "shipped-inert"}, has_blocker=False)))

    def test_unreadable_labels_fail_open(self) -> None:
        self.assertFalse(denied(self._decide(self.CMD, labels=None)))

    def test_unresolvable_repo_allows(self) -> None:
        self.assertFalse(denied(self._decide(self.CMD, labels={"phase"}, repo=None)))

    def test_deny_names_hrse_195(self) -> None:
        payload = self._decide(self.CMD, labels={"phase"})
        reason = payload["hookSpecificOutput"]["permissionDecisionReason"]
        self.assertIn("hrse#195", reason)
        self.assertIn("191", reason)

    def test_pr_merge_via_keyword_denies(self) -> None:
        cmd = f"gh pr merge 1813 --repo {REPO} --squash"
        self.assertTrue(denied(self._decide(cmd, labels={"phase"})))

    def _main_on(self, command: str):
        with mock.patch.object(hook, "resolve_repo") as resolve, \
             mock.patch.object(hook, "labels_for") as labels, \
             mock.patch.object(hook, "issues_closed_by_pr") as pr_read, \
             mock.patch("sys.stdin", mock.MagicMock()), \
             mock.patch("json.load", return_value=bash(command)), \
             mock.patch("builtins.print") as printed:
            hook.main()
        return resolve, labels, pr_read, json.loads(printed.call_args[0][0])

    def test_ambiguous_targets_deny_and_never_read_any_repo(self) -> None:
        # harmonic-forge#1339 operator ruling: each must deny naming the
        # ambiguity, and never phase-check cwd's or a guessed repo.
        # harmonic-forge#1497: the leading-flag row moved to `-R` after the root;
        # before the root it is undecided and F1499's preclose hook denies it.
        for command in ("gh issue close 5 -R a/b --repo c/d",
                        "gh issue close 5 --repo o/r --comment x",
                        "gh pr merge 5 -r -R other/repo",
                        "gh api repos/vitalharmony/hrse/issues/5 -X PATCH -f state=closed "
                        "--template -Rvitalharmony/harmonic-forge"):
            with self.subTest(command=command):
                resolve, labels, pr_read, payload = self._main_on(command)
                resolve.assert_not_called()
                labels.assert_not_called()
                pr_read.assert_not_called()
                self.assertTrue(denied(payload))
                reason = payload["hookSpecificOutput"]["permissionDecisionReason"]
                self.assertIn("ambiguous target repository", reason)

    def test_canonical_merge_and_api_close_are_checked_against_their_repo(self) -> None:
        for command, want in (
                ("gh pr merge 7 --repo o/r --squash --match-head-commit abc", ("o/r", "7")),
                ("gh api repos/o/r/issues/5 -X PATCH -f state=closed", ("o/r", "5"))):
            with self.subTest(command=command), \
                 mock.patch.object(hook, "resolve_repo", side_effect=lambda r, c: r), \
                 mock.patch.object(hook, "labels_for", return_value=set()) as labels, \
                 mock.patch.object(hook, "issues_closed_by_pr", return_value=set()) as pr_read, \
                 mock.patch("sys.stdin", mock.MagicMock()), \
                 mock.patch("json.load", return_value=bash(command)), \
                 mock.patch("builtins.print"):
                hook.main()
                called = pr_read if "merge" in command else labels
                self.assertEqual(called.call_args[0][:2], want)

    def test_a_url_target_with_its_own_repo_flag_reaches_the_url_fallback(self) -> None:
        """harmonic-forge#1497 sticky-wicket round 2, survivor (b): a URL target
        plus a matching `--repo`/`-R` gets no number from batch_auth (main's
        rule, read from gh_argv's parsed positional), so this hook's URL
        fallback names the target and allows an unrelated issue, as on main."""
        for flag in ("--repo", "-R"):
            for verb, path in (("issue close", "issues"), ("pr merge", "pull")):
                command = f"gh {verb} https://github.com/{REPO}/{path}/191 {flag} {REPO}"
                with self.subTest(command=command):
                    self.assertFalse(denied(self._decide(command, labels={"bug"}, closed_issues=set())))
                    self.assertFalse(denied(self._decide(command, labels={"bug"})))

    def test_pr_merge_no_keyword_target_allows(self) -> None:
        cmd = f"gh pr merge 1813 --repo {REPO} --squash"
        self.assertFalse(denied(self._decide(cmd, labels={"phase"}, closed_issues=set())))


class ProcessTests(unittest.TestCase):
    def test_non_bash_allowed(self) -> None:
        self.assertEqual(run_hook({"tool_name": "Read"}), {})

    def test_malformed_payload_allowed(self) -> None:
        result = subprocess.run(
            [sys.executable, str(HOOK)], input="not json",
            capture_output=True, text=True, timeout=30,
        )
        self.assertEqual(json.loads(result.stdout), {})

    def test_unrelated_bash_allowed(self) -> None:
        self.assertEqual(run_hook(bash("git status")), {})

    def test_exempt_close_makes_no_gh_call(self) -> None:
        with mock.patch.object(hook, "labels_for") as labels_mock, \
             mock.patch("sys.stdin", mock.MagicMock()), \
             mock.patch("json.load", return_value=bash(
                 f"gh issue close 191 --repo {REPO} --reason 'not planned'")), \
             mock.patch("builtins.print"):
            hook.main()
        labels_mock.assert_not_called()


# harmonic-forge#2016: inputs `shlex` cannot read (the handoff's Test Cases names).
_P = 'gh issue close 5 -R o/r; echo "unterminated'
_N = "bash -c 'gh issue close 5 -R o/r; echo \"x'"
_M = 'gh pr merge 7 -R o/r --squash; echo "x'
_Q = "gh issue 'close' 5 -R o/r; echo \"x"
_S = "gh api -X PATCH repos/o/r/issues/5 -f state='closed'; echo \"x"
_GQ = "gh api graphql -f query='mutation{closeIssue(input:{issueId:\"1\"})}'; echo \"x"
_IN = 'gh api -X PATCH repos/o/r/issues/5 --input b.json; echo "x'
_G = 'git clean -fdx; echo "unterminated'
_E = 'echo "unterminated'


class _Raises:
    """An `afk_defer` stand-in whose `ask_or_defer` raises."""

    def ask_or_defer(self, *args, **kwargs):
        raise RuntimeError("injected")


def _unreadable_main(command: str, modules: dict | None = None) -> dict:
    """`hook.main()` in process, afk state under a temporary HOME; its JSON or {}."""
    with tempfile.TemporaryDirectory() as home, \
         mock.patch.dict(os.environ, {"HOME": home}), \
         mock.patch.dict(sys.modules, modules or {}), \
         mock.patch("sys.stdin", io.StringIO(json.dumps(
             {"tool_name": "Bash", "tool_input": {"command": command}}))), \
         contextlib.redirect_stdout(io.StringIO()) as out:
        try:
            hook.main()
        except SystemExit:
            pass
    text = out.getvalue().strip()
    return json.loads(text) if text else {}


def _decision(out: dict) -> str | None:
    return (out.get("hookSpecificOutput") or {}).get("permissionDecision")


def _reason(out: dict) -> str:
    return (out.get("hookSpecificOutput") or {}).get("permissionDecisionReason", "")


class UnreadableCommandTests(unittest.TestCase):
    """harmonic-forge#2016: a command `shlex` cannot read asks when its raw text
    names this hook's gated action, and stays silent otherwise (AC2: E)."""

    def test_unreadable_close_asks(self) -> None:
        for command in (_P, _M, _Q):
            with self.subTest(command=command):
                out = _unreadable_main(command)
                self.assertEqual(_decision(out), "ask")
                self.assertEqual(_reason(out), hook.UNREADABLE_ASK)
        self.assertEqual(_unreadable_main(_E), {})

    def test_unreadable_ask_survives_afk_defer_failure(self) -> None:
        for modules in ({"afk_defer": _Raises()}, {"afk_defer": None}):
            with self.subTest(modules=modules):
                out = _unreadable_main(_P, modules)
                self.assertEqual(_decision(out), "ask")
                self.assertEqual(_reason(out), hook.UNREADABLE_ASK)


if __name__ == "__main__":
    unittest.main()
