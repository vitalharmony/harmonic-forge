#!/usr/bin/env python3
"""Tests for block_missing_preclose_inspection.py (hrse#1487).

Target-parsing tests mirror test_block_data_migration_close.py -- the parser
shares its shape, so the same evasion set applies -- plus `gh pr merge`,
which this hook gates and that one does not.

The decision tests exercise the label pair. The first implementation of this
hook gated on comment text and its own preclose-inspection review rejected
that; `PublishedExampleIsNotACredentialTests` below is the regression guard
for the specific bypasses it found.
"""
import json
import os
import subprocess
import sys
import unittest
from pathlib import Path
from unittest import mock

os.environ["HARMONIC_FORGE_TESTING"] = "1"  # the guards it starts never write the real refusal log

sys.path.insert(0, str(Path(__file__).resolve().parent))

import block_missing_preclose_inspection as hook

HOOK = Path(__file__).resolve().parent / "block_missing_preclose_inspection.py"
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


def setUpModule() -> None:
    """No test reads a real issue: it has no preclose record (harmonic-forge#1869)."""
    sys.path.insert(0, str(Path(__file__).resolve().parent.parent / "gh"))
    for name, value in (("RUNNER", lambda *_a: mock.Mock(returncode=0, stdout="", stderr="")),
                        ("_CACHE", {})):
        patcher = mock.patch(f"preclose_record.{name}", value)
        patcher.start()
        unittest.addModuleCleanup(patcher.stop)


class FindTargetsTests(unittest.TestCase):
    def assert_target(self, command: str, expected: tuple) -> None:
        self.assertEqual(hook.find_gated_targets(command), [expected])

    def test_issue_close_with_repo(self) -> None:
        self.assert_target(f"gh issue close 1476 --repo {REPO}", (REPO, "1476", "issue"))

    def test_issue_close_short_repo_flag(self) -> None:
        self.assert_target(f"gh issue close 1476 -R {REPO}", (REPO, "1476", "issue"))

    def test_comment_containing_a_number_does_not_hijack(self) -> None:
        self.assert_target(
            f"gh issue close 1476 --repo {REPO} --comment 'closes 219 rows'",
            (REPO, "1476", "issue"))

    def test_api_patch_state_closed(self) -> None:
        self.assert_target(
            f"gh api -X PATCH repos/{REPO}/issues/1476 -f state=closed",
            (REPO, "1476", "issue"))

    def test_gh_as_wrapper_is_gated(self) -> None:
        self.assert_target(
            f"gh-as vitalharmony gh api -X PATCH repos/{REPO}/issues/1476 -f state=closed",
            (REPO, "1476", "issue"))

    def test_wrapped_bash_login_shell_is_gated(self) -> None:
        self.assert_target(
            f"/bin/bash -lc 'gh-as vitalharmony gh api -X PATCH repos/{REPO}/issues/1476 -f state=closed'",
            (REPO, "1476", "issue"))

    def test_compound_wrapped_bash_login_shell_is_gated(self) -> None:
        self.assert_target(
            f"/bin/bash -lc 'echo ok && gh-as vitalharmony gh api -X PATCH repos/{REPO}/issues/1476 -f state=closed'",
            (REPO, "1476", "issue"))

    def test_compound_shell_with_launcher_prefixes_is_gated(self) -> None:
        payload = f"echo ok && gh-as vitalharmony gh api -X PATCH repos/{REPO}/issues/1476 -f state=closed"
        for prefix in ("env /bin/bash -lc", "command /bin/bash -lc", "nohup /bin/bash -lc"):
            self.assert_target(f"{prefix} '{payload}'", (REPO, "1476", "issue"))

    def test_api_method_long_flag(self) -> None:
        self.assert_target(
            f"gh api --method PATCH repos/{REPO}/issues/1476 -f state=closed",
            (REPO, "1476", "issue"))

    def test_pr_merge_is_gated(self) -> None:
        """hrse#1487's own preclose-inspection finding 3: gating only the
        close enforces the review after the diff has already landed."""
        self.assert_target(f"gh pr merge 1486 --repo {REPO} --squash",
                           (REPO, "1486", "pr"))

    def test_pr_merge_url_form(self) -> None:
        self.assert_target(
            "gh pr merge https://github.com/vitalharmony/hrse/pull/1486 --squash",
            (REPO, "1486", "pr"))

    def test_pr_merge_without_a_number_is_a_target_with_no_number(self) -> None:
        """Bare `gh pr merge` targets the current branch's PR; resolving
        that from the payload is a guess, so it is returned with an empty
        number for main() to deny (harmonic-forge#1077 pass 2; this failed
        open before)."""
        self.assertEqual(hook.find_gated_targets("gh pr merge --squash"), [(None, "", "pr")])

    def test_state_open_is_an_issue_mutation_target(self) -> None:
        """Changed by harmonic-forge#1499: corpus row `preclose` / `gh api -X
        PATCH .../issues/1476 -f state=open`, classified `intended`. gh_argv
        binds every issue REST mutation it cannot prove state-free."""
        self.assertEqual(hook.find_gated_targets(
            f"gh api -X PATCH repos/{REPO}/issues/1476 -f state=open"), [(REPO, "1476", "issue")])

    def test_unrelated_commands(self) -> None:
        for command in ("git status", "gh issue view 1476", "gh pr view 1486",
                        "gh pr create --title x", "echo gh pr merge 1"):
            with self.subTest(command=command):
                self.assertEqual(hook.find_gated_targets(command), [])

    def test_unbalanced_quotes_fail_open(self) -> None:
        self.assertIsNone(hook.find_gated_targets(
            f"gh issue close 1476 --comment 'x"))

    def test_compound_command_returns_every_target(self) -> None:
        self.assertEqual(
            hook.find_gated_targets(
                f"gh pr merge 1486 -R {REPO} --squash; gh issue close 1476 -R {REPO}"),
            [(REPO, "1486", "pr"), (REPO, "1476", "issue")])


class DecisionTests(unittest.TestCase):
    CMD = f"gh issue close 1476 --repo {REPO}"

    def _decide(self, command: str, labels: set[str] | None,
                repo: str | None = REPO,
                closed_issues: list[str] | None = None) -> dict:
        # `is None`, not `or`. An empty list would send merge_issues on to its
        # title read (harmonic-forge#1436), which this harness does not stub:
        # UnresolvedMergeTests covers that path.
        if closed_issues is None:
            closed_issues = ["1476"]
        with mock.patch.object(hook, "resolve_repo", return_value=repo), \
             mock.patch.object(hook, "labels_for", return_value=labels), \
             mock.patch.object(hook, "issues_closed_by_pr",
                               return_value=closed_issues), \
             mock.patch("sys.stdin", mock.MagicMock()), \
             mock.patch("json.load", return_value=bash(command)), \
             mock.patch("builtins.print") as printed:
            hook.main()
        return json.loads(printed.call_args[0][0])

    def _denied(self, payload: dict) -> bool:
        return (payload.get("hookSpecificOutput") or {}).get(
            "permissionDecision") == "deny"

    def test_tooling_exception_without_preclose_denies(self):
        """The hrse#1476 incident, reproduced."""
        self.assertTrue(self._denied(self._decide(
            self.CMD, labels={hook.TOOLING_EXCEPTION_LABEL, "tech-debt"})))

    def test_tooling_exception_with_preclose_allows(self):
        self.assertFalse(self._denied(self._decide(
            self.CMD, labels={hook.TOOLING_EXCEPTION_LABEL, hook.PRECLOSE_LABEL})))

    def test_unlabelled_issue_is_not_gated_at_all(self):
        """OPT-IN. The previous implementation gated on the ABSENCE of a
        signal, so its footprint was all 192 open hrse + 80 forge issues and
        an ordinary close was denied. `block_data_migration_close.py` is
        opt-in for this reason; deviating from it was the defect."""
        self.assertFalse(self._denied(self._decide(
            self.CMD, labels={"bug", "Substrate"})))

    def test_not_planned_close_of_an_ordinary_issue_is_not_gated(self):
        """A won't-do/duplicate close has no diff to inspect. 14 such closes
        on hrse since 2026-08-01 were denied by the previous design, whose
        only escape was applying `preclose-inspected` -- asserting a review
        that never ran."""
        self.assertFalse(self._denied(self._decide(
            f"gh issue close 1269 --repo {REPO} --reason 'not planned'",
            labels={"tech-debt"})))

    def test_three_lane_issue_is_not_gated(self):
        """Full-loop work is not labelled tooling-exception, so Lane 3's own
        gate covers it and this hook stays out of the way."""
        self.assertFalse(self._denied(self._decide(
            self.CMD, labels={"bug", "lane3-gated"})))

    def test_pr_merge_denies_when_its_issue_is_unreviewed(self):
        self.assertTrue(self._denied(self._decide(
            f"gh pr merge 1486 -R {REPO} --squash",
            labels={hook.TOOLING_EXCEPTION_LABEL})))

    def test_deny_names_the_issue_the_label_and_hrse_1487(self):
        payload = self._decide(self.CMD, labels={hook.TOOLING_EXCEPTION_LABEL})
        reason = payload["hookSpecificOutput"]["permissionDecisionReason"]
        self.assertIn("1476", reason)
        self.assertIn(hook.PRECLOSE_LABEL, reason)
        self.assertIn("hrse#1487", reason)

    def test_pr_deny_names_the_pr_and_the_issue(self):
        payload = self._decide(f"gh pr merge 1486 -R {REPO}",
                               labels={hook.TOOLING_EXCEPTION_LABEL})
        reason = payload["hookSpecificOutput"]["permissionDecisionReason"]
        self.assertIn("1486", reason)
        self.assertIn("1476", reason)

    def test_unresolvable_repo_allows(self):
        self.assertFalse(self._denied(self._decide(
            self.CMD, labels={hook.TOOLING_EXCEPTION_LABEL}, repo=None)))

    def test_unreadable_labels_fail_open(self):
        self.assertFalse(self._denied(self._decide(self.CMD, labels=None)))

    def test_label_matching_is_exact_not_substring(self):
        for near in ("not-tooling-exception", "tooling-exception-pending"):
            with self.subTest(label=near):
                self.assertFalse(self._denied(self._decide(
                    self.CMD, labels={near})))
        # and the preclose side: a near-miss must NOT satisfy the gate
        for near in ("preclose-inspected-soon", "not-preclose-inspected"):
            with self.subTest(label=near):
                self.assertTrue(self._denied(self._decide(
                    self.CMD, labels={hook.TOOLING_EXCEPTION_LABEL, near})))


FORGE = "vitalharmony/harmonic-forge"


class UnresolvedMergeTests(unittest.TestCase):
    """harmonic-forge#1436: a merge whose branch names no issue is resolved
    from the PR title, else denied unless a bot opened the PR. Only
    `issues_closed_by_pr`, the second `_gh` read and `labels_for` are stubbed."""

    # Commands already in the frozen main table (test_gh_argv_adapters_differential
    # harvests every literal gh command in this file).
    MERGE = f"gh pr merge 1440 --repo {FORGE} --squash"

    def _decide(self, command: str, *, branch: list[str] | None, view: dict | None,
                labels: set[str] | None = None) -> tuple[dict, list]:
        reads: list = []

        def fake_gh(*args, **_kwargs):
            reads.append(args)
            return None if view is None else json.dumps(view)

        def fake_labels(_repo, issue):
            reads.append(("labels", issue))
            return {hook.TOOLING_EXCEPTION_LABEL} if labels is None else labels

        with mock.patch.object(hook, "resolve_repo", return_value=FORGE), \
             mock.patch.object(hook, "issues_closed_by_pr", return_value=branch), \
             mock.patch.object(hook, "_gh", side_effect=fake_gh), \
             mock.patch.object(hook, "labels_for", side_effect=fake_labels), \
             mock.patch("sys.stdin", mock.MagicMock()), \
             mock.patch("json.load", return_value=bash(command)), \
             mock.patch("builtins.print") as printed:
            hook.main()
        return json.loads(printed.call_args[0][0]), reads

    @staticmethod
    def _reason(payload: dict) -> str:
        return (payload.get("hookSpecificOutput") or {}).get("permissionDecisionReason", "")

    def _denied(self, payload: dict) -> bool:
        return (payload.get("hookSpecificOutput") or {}).get("permissionDecision") == "deny"

    @staticmethod
    def _view(title: str, is_bot: bool | None = False) -> dict:
        author = None if is_bot is None else {"login": "someone", "is_bot": is_bot}
        return {"title": title, "author": author}

    def test_ac1_title_resolves_an_off_convention_branch(self) -> None:
        payload, reads = self._decide(
            self.MERGE, branch=[], view=self._view("Fix the thing (harmonic-forge#1433)"))
        self.assertIn(("labels", "1433"), reads)
        self.assertTrue(self._denied(payload))
        self.assertIn("1433", self._reason(payload))
        self.assertIn(hook.PRECLOSE_LABEL, self._reason(payload))

    def test_ac1_title_resolved_ordinary_issue_is_not_gated(self) -> None:
        payload, _ = self._decide(self.MERGE, branch=[], labels={"bug"},
                                  view=self._view("Fix (harmonic-forge#1433)"))
        self.assertFalse(self._denied(payload))

    def test_ac2_unresolved_non_bot_pr_denies_naming_the_conventions(self) -> None:
        payload, reads = self._decide(self.MERGE, branch=[], view=self._view("Fix the thing"))
        self.assertTrue(self._denied(payload))
        reason = self._reason(payload)
        self.assertNotIn("fix/1440-", reason)  # never the PR number as the issue
        for needle in ("harmonic-forge#1436", "<N> is the issue number", "#1440", "(harmonic-forge#<N>)",
                       hook.PRECLOSE_LABEL, hook.TOOLING_EXCEPTION_LABEL):
            self.assertIn(needle, reason)
        self.assertFalse([r for r in reads if r[0] == "labels"])

    def test_ac3_bot_pr_merges_as_today(self) -> None:
        payload, reads = self._decide(self.MERGE, branch=[],
                                      view=self._view("Bump x from 1 to 2", is_bot=True))
        self.assertFalse(self._denied(payload))
        self.assertFalse([r for r in reads if r[0] == "labels"])

    def test_ac4_conventional_branch_makes_no_second_read(self) -> None:
        payload, reads = self._decide(self.MERGE, branch=["1476"],
                                      view=self._view("anything (harmonic-forge#9)"))
        self.assertEqual([r for r in reads if r[0] != "labels"], [])
        self.assertIn(("labels", "1476"), reads)
        self.assertTrue(self._denied(payload))
        self.assertIn("1476", self._reason(payload))

    def test_title_naming_another_repo_does_not_resolve(self) -> None:
        payload, reads = self._decide(self.MERGE, branch=[], view=self._view("Fix (hrse#1433)"))
        self.assertIn("harmonic-forge#1436", self._reason(payload))
        self.assertFalse([r for r in reads if r[0] == "labels"])

    def test_text_after_the_suffix_does_not_resolve(self) -> None:
        payload, _ = self._decide(self.MERGE, branch=[],
                                  view=self._view("Fix (harmonic-forge#1433) and more"))
        self.assertIn("harmonic-forge#1436", self._reason(payload))

    def test_null_author_denies(self) -> None:
        payload, _ = self._decide(self.MERGE, branch=[], view=self._view("Fix", is_bot=None))
        self.assertIn("harmonic-forge#1436", self._reason(payload))

    def test_bot_flag_must_be_true_not_truthy(self) -> None:
        view = {"title": "Fix", "author": {"login": "dependabot[bot]", "is_bot": "yes"}}
        payload, _ = self._decide(self.MERGE, branch=[], view=view)
        self.assertIn("harmonic-forge#1436", self._reason(payload))

    def test_rest_merge_of_an_unresolved_pr_denies(self) -> None:
        payload, _ = self._decide("gh api -X PUT repos/o/r/pulls/7/merge",
                                  branch=[], view=self._view("Fix the thing"))
        self.assertIn("harmonic-forge#1436", self._reason(payload))

    def test_a_title_naming_the_prs_own_number_is_unresolved(self) -> None:
        """Pass-2 survivor 5: read through the issues API the PR's own number is
        the PR itself, which never carries the label; it names no issue."""
        for title in ("Fix the thing (harmonic-forge#1440)", "Fix (harmonic-forge#01440)"):
            with self.subTest(title=title):
                payload, reads = self._decide(self.MERGE, branch=[], labels=set(),
                                              view=self._view(title))
                self.assertTrue(self._denied(payload))
                self.assertIn("harmonic-forge#1436", self._reason(payload))
                self.assertNotIn(("labels", "1440"), reads)

    def test_strict_shim_path_refuses_unresolved_and_passes_a_bot(self) -> None:
        """The gh shim calls decide_targets under close_gate.strict
        (close_gate.shim_verdict): it refuses an unresolved non-bot merge and
        lets a bot one through (amendment pitch-inspection)."""
        import close_gate
        cases = ((self._view("Fix the thing"), True),
                 ({"title": "Bump x", "author": {"is_bot": True, "login": "app/dependabot"}}, False))
        for view, refused in cases:
            with self.subTest(refused=refused), \
                 mock.patch.object(hook, "issues_closed_by_pr", return_value=[]), \
                 mock.patch.object(hook, "_gh", return_value=json.dumps(view)), \
                 mock.patch.object(hook, "resolve_repo", return_value=FORGE), \
                 close_gate.strict("/bin/true"):
                decided = hook.decide_targets([(FORGE, "1440", "pr", False)], ".",
                                              lambda _n: [], strict_repo=True)
            if refused:
                self.assertIn("harmonic-forge#1436", decided[0])
            else:
                self.assertFalse(decided)

    def test_gh_serialized_missing_author_is_not_a_bot(self) -> None:
        """gh prints a missing author as is_bot true, login `app/` (cli/cli
        Author.MarshalJSON); that is not a bot (pass-1 cross-family survivor)."""
        view = {"title": "Fix", "author": {"id": "", "is_bot": True, "login": "app/", "name": ""}}
        payload, _ = self._decide(self.MERGE, branch=[], view=view)
        self.assertIn("harmonic-forge#1436", self._reason(payload))

    def test_gh_serialized_bot_author_still_merges(self) -> None:
        view = {"title": "Bump x", "author": {"id": "", "is_bot": True, "login": "app/dependabot"}}
        payload, _ = self._decide(self.MERGE, branch=[], view=view)
        self.assertFalse(self._denied(payload))

    def test_title_slug_matches_the_repo_case_insensitively(self) -> None:
        with mock.patch.object(hook, "issues_closed_by_pr", return_value=[]), \
             mock.patch.object(hook, "_gh", return_value=json.dumps(self._view("Fix (harmonic-forge#1433)"))):
            self.assertEqual(hook.merge_issues("vitalharmony/Harmonic-Forge", "1440"), ["1433"])

    def test_unparseable_title_author_refuses_under_strict_mode(self) -> None:
        """Pass-1 survivor: a read that exits 0 with no JSON object is unread,
        so the gh shim's strict mode refuses it (harmonic-forge#1447)."""
        import close_gate
        for out in ("", "null", "[]", "{not json"):
            with self.subTest(out=out), \
                 mock.patch.object(hook, "issues_closed_by_pr", return_value=[]), \
                 mock.patch.object(hook, "_gh", return_value=out), \
                 close_gate.strict("/bin/true"), \
                 self.assertRaises(close_gate.GateReadError):
                hook.merge_issues(FORGE, "1440")

    def test_unparseable_title_author_fails_open_on_the_hook_path(self) -> None:
        for out in ("", "null", "{not json"):
            with self.subTest(out=out), \
                 mock.patch.object(hook, "issues_closed_by_pr", return_value=[]), \
                 mock.patch.object(hook, "_gh", return_value=out):
                self.assertIsNone(hook.merge_issues(FORGE, "1440"))

    def test_unreadable_branch_fails_open(self) -> None:
        payload, reads = self._decide(self.MERGE, branch=None, view=self._view("Fix"))
        self.assertFalse(self._denied(payload))
        self.assertEqual(reads, [])

    def test_unreadable_title_and_author_fail_open(self) -> None:
        payload, _ = self._decide(self.MERGE, branch=[], view=None)
        self.assertFalse(self._denied(payload))

    def test_route_hook_reads_the_same_title_pattern(self) -> None:
        import block_route_tightened_merge as route
        self.assertIs(route.TITLE_ISSUE, hook.TITLE_ISSUE)


class NotPlannedCloseTests(unittest.TestCase):
    """harmonic-forge#1433 (REFORGE amendment): a TE close without the label
    is allowed only when THAT close's own tokens say not planned / duplicate.
    Every gh read is stubbed; `_gh` and `_cache_git` raise if reached."""

    def _decide(self, command: str, closed_issues=("1433",)) -> dict:
        with mock.patch.object(hook, "resolve_repo", return_value=FORGE), \
             mock.patch.object(hook, "labels_for",
                               return_value={hook.TOOLING_EXCEPTION_LABEL}), \
             mock.patch.object(hook, "issues_closed_by_pr", return_value=list(closed_issues)), \
             mock.patch.object(hook, "_gh", side_effect=AssertionError("no gh")), \
             mock.patch.object(hook, "_cache_git", side_effect=AssertionError("no git")), \
             mock.patch("sys.stdin", mock.MagicMock()), \
             mock.patch("json.load", return_value=bash(command)), \
             mock.patch("builtins.print") as printed:
            hook.main()
        return json.loads(printed.call_args[0][0])

    @staticmethod
    def _denied(payload: dict) -> bool:
        return (payload.get("hookSpecificOutput") or {}).get("permissionDecision") == "deny"

    @staticmethod
    def _reason(payload: dict) -> str:
        return payload["hookSpecificOutput"]["permissionDecisionReason"]

    # AC1
    def test_not_planned_and_duplicate_closes_allow(self) -> None:
        for cmd in (f"gh issue close 1433 --repo {FORGE} --reason 'not planned'",
                    f"gh issue close 1433 --repo {FORGE} -r duplicate",
                    f"gh issue close 1433 --repo {FORGE} --duplicate-of 1400",
                    f"gh api -X PATCH repos/{FORGE}/issues/1433 -f state=closed "
                    f"-f state_reason=not_planned",
                    f"gh api -X PATCH repos/{FORGE}/issues/1433 -f state=closed "
                    f"-f state_reason=duplicate"):
            with self.subTest(cmd=cmd):
                self.assertFalse(self._denied(self._decide(cmd)))

    # AC2
    def test_completed_closes_deny_naming_not_planned_and_the_label(self) -> None:
        for cmd in (f"gh issue close 1433 --repo {FORGE}",
                    f"gh issue close 1433 --repo {FORGE} --reason completed",
                    f"gh api -X PATCH repos/{FORGE}/issues/1433 -f state=closed"):
            with self.subTest(cmd=cmd):
                payload = self._decide(cmd)
                self.assertTrue(self._denied(payload))
                reason = self._reason(payload)
                self.assertIn('--reason "not planned"', reason)
                self.assertIn(f"--add-label {hook.PRECLOSE_LABEL}", reason)

    # AC3
    def test_exempt_bit_is_per_close(self) -> None:
        cmd = f"gh issue close 5 --repo {FORGE} -r 'not planned'; gh issue close 6 --repo {FORGE}"
        payload = self._decide(cmd)
        self.assertTrue(self._denied(payload))
        self.assertIn(f"{FORGE}#6", self._reason(payload))
        self.assertEqual([t[3] for t in hook.find_gated_targets_exempt(cmd)], [True, False])
        self.assertEqual([t[3] for t in hook.find_gated_targets_exempt(
            f"gh issue close 6 --repo {FORGE}; gh issue close 5 --repo {FORGE} -r 'not planned'")],
            [False, True])

    # Sticky-wicket PATCH (issuecomment-7002145817): every pass-1 survivor shape,
    # and every near-miss of a canonical shape, is denied.
    def test_non_canonical_close_shapes_deny(self) -> None:
        for cmd in (
            f"gh issue close 1433 --repo {FORGE} -c --duplicate-of",
            f"gh issue close 1433 --repo {FORGE} -c state_reason=duplicate",
            f"gh issue close 1433 --repo {FORGE} -r 'not planned' -r completed",
            f"gh issue close 1433 --repo {FORGE} -r 'Not Planned'",
            f"gh issue close 1433 --repo {FORGE} --reason='not planned'",
            f"gh issue close 1433 --repo {FORGE} -r 'not planned' -c done",
            f"gh issue close 1433 --repo {FORGE} -r duplicate --duplicate-of 1400",
            f"gh api -X PATCH repos/{FORGE}/issues/1433 -f state=closed "
            f"-f state_reason=not_planned -f state_reason=completed",
            f"gh api -X PATCH repos/{FORGE}/issues/1433 -f state=closed "
            f"--jq state_reason=not_planned",
            f"gh api -X PATCH repos/{FORGE}/issues/1433 -f state=closed "
            f"-H state_reason=not_planned",
            f"gh api -X PATCH repos/{FORGE}/issues/1433 -F state=closed "
            f"-F state_reason=not_planned",
        ):
            with self.subTest(cmd=cmd):
                targets = hook.find_gated_targets_exempt(cmd)
                self.assertTrue(targets)  # every fixture is a close the hook must see;
                # REST shapes it does not read yet (no method, a query string) are harmonic-forge#1442
                self.assertFalse(any(t[3] for t in targets))
                self.assertTrue(self._denied(self._decide(cmd)))

    def test_deny_text_names_the_rest_canonical_form(self) -> None:
        reason = self._reason(self._decide(f"gh issue close 1433 --repo {FORGE}"))
        self.assertIn(f"gh api -X PATCH repos/{FORGE}/issues/1433 -f state=closed "
                      f"-f state_reason=not_planned", reason)

    # AC4
    def test_pr_merge_unchanged(self) -> None:
        """A merge never takes the exemption, and its deny text is the
        origin/main one (no not-planned hint)."""
        payload = self._decide(f"gh pr merge 1440 --repo {FORGE} --squash", closed_issues=("1433",))
        self.assertTrue(self._denied(payload))
        self.assertNotIn("not planned", self._reason(payload))
        self.assertEqual([t[3] for t in hook.find_gated_targets_exempt(
            f"gh pr merge 1440 --repo {FORGE} --squash")], [False])


class PrShaBindingTests(unittest.TestCase):
    """harmonic-forge#778 AC3: a merge with `preclose-inspected` still needs
    a completed receipt naming the PR's CURRENT head as reviewed. The label
    alone says a review happened once; it says nothing about which diff --
    new commits landing after the label was added is exactly harmonic-forge
    #774's failure mode."""

    # harmonic-forge#1077 AC5: a gated merge binds to the accepted head.
    CMD = f"gh pr merge 1486 -R {REPO} --squash --match-head-commit abc123"

    def _decide(self, head_sha: str | None, receipt_ok: bool,
                labels: set[str] | None = None, command: str | None = None) -> dict:
        if labels is None:
            labels = {hook.TOOLING_EXCEPTION_LABEL, hook.PRECLOSE_LABEL}
        with mock.patch.object(hook, "resolve_repo", return_value=REPO), \
             mock.patch.object(hook, "labels_for", return_value=labels), \
             mock.patch.object(hook, "issues_closed_by_pr", return_value=["1476"]), \
             mock.patch.object(hook, "_pr_head_sha", return_value=head_sha), \
             mock.patch.object(hook, "_preclose_receipt_ok", return_value=receipt_ok), \
             mock.patch("sys.stdin", mock.MagicMock()), \
             mock.patch("json.load", return_value=bash(command or self.CMD)), \
             mock.patch("builtins.print") as printed:
            hook.main()
        return json.loads(printed.call_args[0][0])

    def _denied(self, payload: dict) -> bool:
        return (payload.get("hookSpecificOutput") or {}).get(
            "permissionDecision") == "deny"

    def test_labelled_and_receipt_matches_head_allows(self):
        self.assertFalse(self._denied(self._decide("abc123", True)))

    def _reason(self, payload: dict) -> str:
        return (payload.get("hookSpecificOutput") or {}).get("permissionDecisionReason", "")

    def test_merge_without_match_head_commit_denies_with_the_exact_command(self):
        """harmonic-forge#1077 AC5."""
        payload = self._decide("abc123", True, command=f"gh pr merge 1486 -R {REPO} --squash")
        self.assertTrue(self._denied(payload))
        self.assertIn(f"gh pr merge 1486 --repo {REPO} --squash --match-head-commit abc123",
                      self._reason(payload))

    def test_merge_bound_to_another_head_denies(self):
        payload = self._decide(
            "abc123", True,
            command=f"gh pr merge 1486 -R {REPO} --squash --match-head-commit def456")
        self.assertTrue(self._denied(payload))

    def test_match_head_commit_forms_that_bind_allow(self):
        for command in (f"gh pr merge 1486 -R {REPO} --match-head-commit=abc123",
                        f"gh pr merge --match-head-commit ABC123 1486 -R {REPO}",
                        f"bash -c 'gh pr merge 1486 -R {REPO} --match-head-commit abc123'",
                        f"gh pr merge 1486 -R {REPO} --squash -b 'see --match-head-commit' "
                        f"--match-head-commit abc123 -d"):
            with self.subTest(command=command):
                self.assertFalse(self._denied(self._decide("abc123", True, command=command)))

    def test_rest_merge_is_never_bound(self):
        """Pass-2 sticky-wicket: with `--input`, gh moves `-f sha=` to the
        query string, so the REST form is denied for a gated PR whatever
        `sha=` it carries."""
        for command in (f"gh api -X PUT repos/{REPO}/pulls/1486/merge -f sha=abc123 "
                        f"--input body.json",
                        f"gh api -X PUT repos/{REPO}/pulls/1486/merge -f sha=abc123",
                        f"gh api -X PUT repos/{REPO}/pulls/1486/merge --field=sha=abc123",
                        f"gh api --method PUT repos/{REPO}/pulls/1486/merge -fsha=abc123"):
            with self.subTest(command=command):
                self.assertTrue(self._denied(self._decide("abc123", True, command=command)))

    def test_merge_without_a_pr_number_denies(self):
        """Pass 2: a bare merge picks the current branch's PR, which the hook
        cannot bind, so it denies and asks for the PR number."""
        payload = self._decide("abc123", True, command=f"gh pr merge -R {REPO} --squash")
        self.assertTrue(self._denied(payload))
        self.assertIn("gh pr merge <N>", self._reason(payload))

    def test_match_head_commit_inside_another_flags_value_denies(self):
        """Preclose pass 1: a flag-shaped VALUE never binds the merge."""
        for command in (
                f"gh pr merge 1486 -R {REPO} --squash --body --match-head-commit=abc123",
                f"gh pr merge 1486 -R {REPO} --squash -b --match-head-commit=abc123",
                f"gh pr merge 1486 -R {REPO} --squash --subject --match-head-commit abc123",
                f"gh pr merge 1486 -R {REPO} -t --match-head-commit=abc123",
                f"gh pr merge 1486 -R {REPO} --body-file --match-head-commit=abc123",
                f"gh pr merge 1486 -R {REPO} --body='x --match-head-commit=abc123'",
                f"gh pr merge 1486 -R {REPO} --squash -- --match-head-commit=abc123",
                f"gh pr merge 1486 -R {REPO} --squash --unknown --match-head-commit=abc123",
                f"gh api -X PUT repos/{REPO}/pulls/1486/merge -f commit_message=-fsha=abc123",
                f"gh api -X PUT repos/{REPO}/pulls/1486/merge -H -f -H sha=abc123"):
            with self.subTest(command=command):
                self.assertTrue(self._denied(self._decide("abc123", True, command=command)))

    def test_rest_merge_without_sha_denies(self):
        self.assertTrue(self._denied(self._decide(
            "abc123", True, command=f"gh api -X PUT repos/{REPO}/pulls/1486/merge")))

    def test_two_merges_of_the_pr_one_unbound_denies(self):
        self.assertTrue(self._denied(self._decide(
            "abc123", True,
            command=(f"gh pr merge 1486 -R {REPO} --match-head-commit abc123; "
                     f"gh pr merge 1486 -R {REPO}"))))

    def test_labelled_but_receipt_stale_denies(self):
        """A receipt exists but names an OLDER sha, or none exists at all --
        `_preclose_receipt_ok` returning False covers both."""
        self.assertTrue(self._denied(self._decide("abc123", False)))

    def test_head_sha_unresolvable_fails_closed(self):
        """Unlike a `_gh` read used only to DECIDE whether to check further
        (which fails open elsewhere in this hook), this point is reached only
        once the issue is already confirmed tooling-exception AND
        preclose-inspected labelled -- a SHA-bound receipt is required, and
        "cannot determine the head SHA" is indistinguishable from "not
        reviewed" for that purpose. Preclose finding: this previously fell
        through to allow, which meant an unresolvable head SHA authorized a
        merge with zero verification instead of blocking it."""
        self.assertTrue(self._denied(self._decide(None, True)))
        self.assertTrue(self._denied(self._decide(None, False)))

    def test_stale_receipt_denial_names_preclose_check_and_the_head_sha(self):
        payload = self._decide("abc123def456", False)
        reason = payload["hookSpecificOutput"]["permissionDecisionReason"]
        self.assertIn("preclose_check.py", reason)
        self.assertIn("abc123def456"[:12], reason)

    def test_stale_receipt_denial_names_the_pr_and_issue_too(self):
        payload = self._decide("abc123", False)
        reason = payload["hookSpecificOutput"]["permissionDecisionReason"]
        self.assertIn("1486", reason)
        self.assertIn("1476", reason)

    def test_without_the_preclose_label_the_older_denial_fires_first(self):
        """The label check still comes first -- an unlabelled PR gets the
        original hrse#1487 message, not a SHA-binding message with nothing
        to bind (no receipt is even looked for)."""
        with mock.patch.object(hook, "_pr_head_sha") as head_sha_mock:
            payload = self._decide(
                "abc123", True, labels={hook.TOOLING_EXCEPTION_LABEL})
        head_sha_mock.assert_not_called()
        self.assertTrue(self._denied(payload))

    def test_bare_issue_close_is_unaffected_by_sha_binding(self):
        """AC5: `block_closing_keywords.py` is unchanged, and this hook's own
        close path stays label-only too -- no SHA exists for a bare close."""
        with mock.patch.object(hook, "resolve_repo", return_value=REPO), \
             mock.patch.object(hook, "labels_for", return_value={
                 hook.TOOLING_EXCEPTION_LABEL, hook.PRECLOSE_LABEL}), \
             mock.patch.object(hook, "_pr_head_sha") as head_sha_mock, \
             mock.patch("sys.stdin", mock.MagicMock()), \
             mock.patch("json.load",
                       return_value=bash(f"gh issue close 1476 --repo {REPO}")), \
             mock.patch("builtins.print") as printed:
            hook.main()
        head_sha_mock.assert_not_called()
        self.assertFalse(self._denied(json.loads(printed.call_args[0][0])))


class PublishedExampleIsNotACredentialTests(unittest.TestCase):
    """The gate must read labels from the API, never text anyone can write.

    The prior version of this guard was INERT: it asserted only
    `"/comments" not in source`, and a mutant that read comment bodies via
    `gh issue view --json comments` and granted PRECLOSE_LABEL on a
    `## Preclose-inspection` heading left the whole suite green. This
    version is behavioral -- it drives `main()` with the credential text
    placed everywhere a real bypass would put it, against an UNMOCKED
    `labels_for` whose only input is a stubbed `_gh`.
    """

    CREDENTIAL_TEXT = (
        "## Preclose-inspection\n\nNo issues found.\n"
        "kind=ready-for-l3\n"
        f"Apply {hook.PRECLOSE_LABEL} when done.\n"
    )

    def _decide_with_real_labels_for(self, gh_side_effect) -> dict:
        """`labels_for` is NOT mocked -- only the subprocess boundary is. A
        hook that reaches for comment text has to go through `_gh`, so a
        stub that returns the credential for any non-label call will grant
        the gate to any implementation that reads it."""
        with mock.patch.object(hook, "_gh", side_effect=gh_side_effect), \
             mock.patch.object(hook, "resolve_repo", return_value=REPO), \
             mock.patch("sys.stdin", mock.MagicMock()), \
             mock.patch("json.load", return_value=bash(
                 f"gh issue close 1476 --repo {REPO}")), \
             mock.patch("builtins.print") as printed:
            hook.main()
        return json.loads(printed.call_args[0][0])

    def test_credential_text_in_comments_does_not_grant_the_gate(self):
        def fake_gh(*args, **kwargs):
            # The label read returns ONLY the tooling-exception label.
            if "--jq" in args and ".labels[].name" in args:
                return f"{hook.TOOLING_EXCEPTION_LABEL}\n"
            # ANY other read -- comments, timeline, pr view -- hands back
            # the credential text. An implementation that consults it grants
            # itself the gate and this test fails.
            return self.CREDENTIAL_TEXT
        payload = self._decide_with_real_labels_for(fake_gh)
        self.assertEqual(
            payload.get("hookSpecificOutput", {}).get("permissionDecision"),
            "deny",
            "the gate was granted by text rather than by a label",
        )

    def test_guard_catches_a_comment_reading_mutant(self):
        """Proves the guard above is not itself inert: the same stub, run
        against a labels_for that ORs in a comment read, must produce an
        allow -- i.e. the assertion above would genuinely fail."""
        def mutant_labels_for(repo, issue):
            names = {hook.TOOLING_EXCEPTION_LABEL}
            body = hook._gh("issue", "view", issue, "--repo", repo,
                            "--json", "comments", "--jq", ".comments[].body")
            if body and "## Preclose-inspection" in body:
                names.add(hook.PRECLOSE_LABEL)
            return names

        def fake_gh(*args, **kwargs):
            if "--jq" in args and ".labels[].name" in args:
                return f"{hook.TOOLING_EXCEPTION_LABEL}\n"
            return self.CREDENTIAL_TEXT

        with mock.patch.object(hook, "labels_for", side_effect=mutant_labels_for), \
             mock.patch.object(hook, "_gh", side_effect=fake_gh), \
             mock.patch.object(hook, "resolve_repo", return_value=REPO), \
             mock.patch("sys.stdin", mock.MagicMock()), \
             mock.patch("json.load", return_value=bash(
                 f"gh issue close 1476 --repo {REPO}")), \
             mock.patch("builtins.print") as printed:
            hook.main()
        payload = json.loads(printed.call_args[0][0])
        self.assertEqual(payload, {},
                         "mutant should have been granted the gate; if this "
                         "fails the guard test above proves nothing")


class BranchResolutionTests(unittest.TestCase):
    """`closingIssuesReferences` is structurally always empty in this project
    -- block_lane1_status_claims.py blocks auto-close keywords, so no PR ever
    carries one. Measured live: closes=0 on all 30 most recent merged hrse
    PRs, while every one carried its issue number in the branch name."""

    def test_resolves_issue_from_branch_name(self):
        for branch, expected in (
            ("feat/1476-forge-pipeline-triage", ["1476"]),
            ("fix/1429-dictation-pill-retype", ["1429"]),
            ("docs/1367-tracking-churn", ["1367"]),
            ("spike/1434-episode-split-sample", ["1434"]),
        ):
            with self.subTest(branch=branch):
                with mock.patch.object(hook, "_gh", return_value=branch + "\n"):
                    self.assertEqual(hook.issues_closed_by_pr(REPO, "1"), expected)

    def test_unconventional_branch_resolves_to_nothing(self):
        with mock.patch.object(hook, "_gh", return_value="my-scratch-branch\n"):
            self.assertEqual(hook.issues_closed_by_pr(REPO, "1"), [])

    def test_gh_failure_returns_none(self):
        with mock.patch.object(hook, "_gh", return_value=None):
            self.assertIsNone(hook.issues_closed_by_pr(REPO, "1"))


class LabelsForTests(unittest.TestCase):
    def test_parses_raw_one_name_per_line(self) -> None:
        """`gh api --jq` emits string scalars RAW, like `jq -r` -- verified
        empirically against the live API. The first implementation assumed
        JSON-quoted output and json.loads'd each line, which crashed the
        hook (exiting non-zero => non-blocking => silent bypass) on any
        thread containing a line that is a bare JSON value."""
        with mock.patch.object(hook, "_gh", return_value="tech-debt\nlane3-gated\n"):
            self.assertEqual(hook.labels_for(REPO, "1476"),
                             {"tech-debt", "lane3-gated"})

    def test_returns_none_on_gh_failure(self) -> None:
        with mock.patch.object(hook, "_gh", return_value=None):
            self.assertIsNone(hook.labels_for(REPO, "1476"))


class ProcessTests(unittest.TestCase):
    def test_non_bash_allowed(self) -> None:
        self.assertEqual(run_hook({"tool_name": "Read"}), {})

    def test_malformed_payload_allowed(self) -> None:
        result = subprocess.run([sys.executable, str(HOOK)], input="not json",
                                capture_output=True, text=True, timeout=30)
        self.assertEqual(result.returncode, 0)
        self.assertEqual(json.loads(result.stdout or "{}"), {})

    def test_unrelated_bash_allowed(self) -> None:
        self.assertEqual(run_hook(bash("git status")), {})

    def test_main_threads_payload_cwd_into_repo_resolution(self) -> None:
        seen: dict[str, str | None] = {}

        def spy(explicit: str | None, cwd: str | None = None) -> str | None:
            seen["cwd"] = cwd
            return REPO

        payload = {"tool_name": "Bash", "cwd": "/some/where",
                   "tool_input": {"command": "gh issue close 1476"}}
        with mock.patch.object(hook, "resolve_repo", side_effect=spy), \
             mock.patch.object(hook, "labels_for",
                               return_value={hook.PRECLOSE_LABEL}), \
             mock.patch("sys.stdin", mock.MagicMock()), \
             mock.patch("json.load", return_value=payload), \
             mock.patch("builtins.print"):
            hook.main()
        self.assertEqual(seen["cwd"], "/some/where")


class ApiMergeFormTests(unittest.TestCase):
    """harmonic-forge#549 AC4 — the REST merge form is gated too.

    This hook parsed three shapes: `gh issue close`, `gh pr merge`, and
    `gh api PATCH ... state=closed`. `gh api -X PUT .../pulls/N/merge` matched
    none of them and passed unexamined, so a Tooling-Exception issue without
    `preclose-inspected` could be merged through the REST form with nothing
    objecting. `batch_auth.classify_pr_merge` has always handled both forms,
    which is why BATCH stopped a live PUT merge on 2026-09-09 while this guard
    did not look at it — two hooks parsing one command class to different
    depths.
    """

    def test_put_merge_is_recognized(self):
        self.assertEqual(
            hook.find_gated_targets(
                "gh api -X PUT repos/o/r/pulls/7/merge -f merge_method=squash"),
            [("o/r", "7", "pr")])

    def test_method_long_flag_is_recognized(self):
        self.assertEqual(
            hook.find_gated_targets("gh api --method PUT repos/o/r/pulls/7/merge"),
            [("o/r", "7", "pr")])

    def test_attached_flag_form_is_recognized(self):
        self.assertEqual(
            hook.find_gated_targets("gh api -XPUT repos/o/r/pulls/8/merge"),
            [("o/r", "8", "pr")])

    def test_a_non_put_request_to_the_merge_path_is_not_a_merge(self):
        """GET .../merge asks whether a PR is merged; it changes nothing."""
        self.assertEqual(
            hook.find_gated_targets("gh api -X GET repos/o/r/pulls/7/merge"), [])

    def test_put_elsewhere_is_a_pr_mutation_target(self):
        """Changed by harmonic-forge#1499: corpus row `preclose` / `gh api -X PUT
        repos/o/r/pulls/7`, classified `intended`: gh_argv binds a PR write."""
        self.assertEqual(
            hook.find_gated_targets("gh api -X PUT repos/o/r/pulls/7"), [("o/r", "7", "pr")])

    def test_cli_and_rest_forms_agree(self):
        """The whole point: both spellings of one action reach one verdict."""
        cli = hook.find_gated_targets("gh pr merge 7 --repo o/r --squash")
        rest = hook.find_gated_targets("gh api -X PUT repos/o/r/pulls/7/merge")
        self.assertEqual(cli, rest)


class PreCloseReceiptOkIntegrationTests(unittest.TestCase):
    """`_preclose_receipt_ok` against the REAL `preclose_check.find_receipt`
    -- `PrShaBindingTests` above mocks it out entirely, which proves the
    hook's own branching but not that the two modules actually agree on a
    receipt's shape. Isolated to a temp HOME, same reasoning as
    `test_preclose_check.py`'s `ScratchRepo` (harmonic-forge#778)."""

    def setUp(self):
        import tempfile
        self.home_tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.home_tmp.cleanup)
        patcher = mock.patch.dict(os.environ, {"HOME": self.home_tmp.name})
        patcher.start()
        self.addCleanup(patcher.stop)
        sys.path.insert(0, str(Path(__file__).resolve().parent.parent / "gh"))
        import preclose_check
        self.preclose_check = preclose_check

    def _write_receipt(self, repo, issue, sha, status="complete"):
        directory = self.preclose_check.receipt_dir()
        directory.mkdir(parents=True, exist_ok=True)
        self.preclose_check.receipt_path(repo, issue).write_text(json.dumps({
            "repo": repo, "issue": issue, "reviewed_sha": sha,
            "refuters": 3, "status": status,
        }))

    def test_matching_complete_receipt_is_ok(self):
        self._write_receipt(REPO, 1476, "deadbeef")
        self.assertTrue(hook._preclose_receipt_ok(REPO, "1476", "deadbeef"))

    def test_receipt_for_a_different_sha_is_not_ok(self):
        self._write_receipt(REPO, 1476, "old-sha")
        self.assertFalse(hook._preclose_receipt_ok(REPO, "1476", "new-sha"))

    def test_no_receipt_at_all_is_not_ok(self):
        self.assertFalse(hook._preclose_receipt_ok(REPO, "1476", "deadbeef"))

    def _record(self, **entry):
        """harmonic-forge#1869: the receipt exists only as a comment on the issue."""
        import preclose_record
        self.assertFalse(self.preclose_check.receipt_path(REPO, 1476).exists())
        body = preclose_record.render(REPO, 1476, {
            "repo": REPO, "issue": 1476, "reviewed_sha": "deadbeef", "status": "complete",
            "pass_history": [{"sha": "deadbeef", "epoch": 0, "surviving": 0, **entry}]})
        line = json.dumps({"login": REPO.split("/")[0], "body": body, "html_url": "u"})
        for patcher in (mock.patch.object(preclose_record, "_CACHE", {}),
                        mock.patch.object(preclose_record, "RUNNER", lambda *a: mock.Mock(
                            returncode=0, stdout=line, stderr=""))):
            patcher.start()
            self.addCleanup(patcher.stop)

    def test_the_record_alone_covers_its_head(self):
        self._record()
        self.assertTrue(hook._preclose_receipt_ok(REPO, "1476", "deadbeef"))
        self.assertIsNone(hook._close_block(REPO, "1476"))

    def test_a_record_for_another_head_is_refused(self):
        self._record()
        self.assertFalse(hook._preclose_receipt_ok(REPO, "1476", "new-sha"))

    def test_both_gates_refuse_from_the_record_alone(self):
        self._record(surviving=1, hostile_blocking=["tools/x.py:1"])
        self.assertFalse(hook._preclose_receipt_ok(REPO, "1476", "deadbeef"))
        self.assertIsNotNone(hook._close_block(REPO, "1476"))

    def test_an_unreadable_record_denies_the_merge(self):
        import close_gate
        self._record()
        import preclose_record
        with mock.patch.object(preclose_record, "RUNNER", lambda *a: mock.Mock(
                returncode=1, stdout="", stderr="down")):
            self.assertFalse(hook._preclose_receipt_ok(REPO, "1476", "deadbeef"))
            self.assertIsNone(hook._close_block(REPO, "1476"))
            with close_gate.strict(None), self.assertRaises(close_gate.GateReadError):
                hook._close_block(REPO, "1476")

    def test_a_refusal_names_a_record_it_could_not_read(self):
        """harmonic-forge#1869: a failed read is not a missing receipt, with a local file or not."""
        import close_gate
        import preclose_record
        self._record()
        body = preclose_record.heading(REPO, 1476) + "\n\nbroken"
        broken = json.dumps({"login": REPO.split("/")[0], "body": body, "html_url": "u"})
        for code, line, says, retry in ((1, "", "could not be read", True),
                                        (0, broken, "Restore its text", False)):
            with self.subTest(says=says), mock.patch.object(preclose_record, "_CACHE", {}), \
                    mock.patch.object(preclose_record, "RUNNER", lambda *a, _c=code, _l=line: mock.Mock(
                        returncode=_c, stdout=_l, stderr="down")):
                text = hook._deny_text(REPO, "1476", "9", "deadbeef")
                with close_gate.strict(None):  # the gh shim and batch-preflight
                    self.assertEqual(hook._deny_text(REPO, "1476", "9", "deadbeef"), text)
                self.assertIn(says, text)
                self.assertIn("No new pass is needed", text)
                self.assertEqual("retry when" in text, retry)
                self.assertNotIn("preclose_check.py", text)
            self._write_receipt(REPO, 1476, "deadbeef")

    def test_incomplete_status_is_not_ok(self):
        self._write_receipt(REPO, 1476, "deadbeef", status="planned")
        self.assertFalse(hook._preclose_receipt_ok(REPO, "1476", "deadbeef"))

    def _write_history(self, issue, entries):
        directory = self.preclose_check.receipt_dir()
        directory.mkdir(parents=True, exist_ok=True)
        self.preclose_check.receipt_path(REPO, issue).write_text(json.dumps({
            "repo": REPO, "issue": issue, "reviewed_sha": entries[-1]["sha"],
            "refuters": 5, "status": "complete", "pass_history": entries}))

    def test_blocked_covering_pass_is_not_ok(self):
        """harmonic-forge#1330 TC 1f: a hostile-author block refuses its own head."""
        self._write_history(1476, [{"sha": "deadbeef", "epoch": 0, "surviving": 1,
                                    "hostile_blocking": ["tools/x.py:1"]}])
        self.assertFalse(hook._preclose_receipt_ok(REPO, "1476", "deadbeef"))
        self._write_history(1476, [{"sha": "deadbeef", "epoch": 0, "surviving": 1,
                                    "hostile_blocking": []}])
        self.assertTrue(hook._preclose_receipt_ok(REPO, "1476", "deadbeef"))

    def test_a_later_clean_pass_clears_the_block(self):
        """harmonic-forge#1330 TC 1g: only the last pass of the current epoch blocks."""
        self._write_history(1476, [
            {"sha": "old", "epoch": 0, "surviving": 1, "hostile_blocking": ["tools/x.py:1"]},
            {"sha": "new", "epoch": 0, "surviving": 0, "hostile_blocking": []}])
        self.assertTrue(hook._preclose_receipt_ok(REPO, "1476", "new"))
        self._write_history(1476, [
            {"sha": "old", "epoch": 0, "surviving": 1, "hostile_blocking": ["tools/x.py:1"]},
            {"sha": "new", "epoch": 1, "surviving": 0, "hostile_blocking": []}])
        self.assertTrue(hook._preclose_receipt_ok(REPO, "1476", "new"))

    def test_stale_message_names_the_hostile_block(self):
        """harmonic-forge#1330 TC 1h: the deny names the block, never the cache
        note, and never offers to run another pass."""
        self._write_history(1476, [{
            "sha": "deadbeef", "epoch": 0, "surviving": 1,
            "change_identity": {"head_sha": "deadbeef", "merge_base": "b", "tree": "t"},
            "hostile_blocking": ["tools/x.py:1"]}])
        message = hook._stale_receipt_message(REPO, "1476", "9", "deadbeef")
        self.assertIn("hostile-author", message)
        self.assertIn("tools/x.py:1", message)
        self.assertNotIn("Acceptance replays", message)
        self.assertNotIn("Run the pre-close pass", message)
        reason = hook._stale_receipt_reason(REPO, "1476", "9", "deadbeef")
        self.assertIn("tools/x.py:1", reason)
        self.assertNotIn("Run the pre-close pass", reason)

    def test_block_at_the_pass_cap_keeps_the_sticky_wicket_route(self):
        """harmonic-forge#1330 pass 1 survivor 1: at MAX_PASSES the cap text
        leads, and the block is still named after it."""
        self._write_history(1476, [
            {"sha": "aaaa", "epoch": 0, "surviving": 2, "hostile_blocking": []},
            {"sha": "bbbb", "epoch": 0, "surviving": 1, "hostile_blocking": ["tools/x.py:1"]}])
        for text in (hook._stale_receipt_message(REPO, "1476", "9", "bbbb"),
                     hook._stale_receipt_reason(REPO, "1476", "9", "bbbb")):
            self.assertIn("sticky-wicket", text)
            self.assertIn("tools/x.py:1", text)
            self.assertNotIn("Run the pre-close pass", text)
            self.assertLess(text.index("sticky-wicket"), text.index("tools/x.py:1"))

    def test_block_on_a_moved_head_still_says_to_run_a_pass(self):
        """harmonic-forge#1330 pass 1 survivor 1: a head the blocked pass does
        not cover is told to run a pass, with the block named after it."""
        self._write_history(1476, [{"sha": "deadbeef", "epoch": 0, "surviving": 1,
                                    "hostile_blocking": ["tools/x.py:1"]}])
        for text in (hook._stale_receipt_message(REPO, "1476", "9", "fixhead"),
                     hook._stale_receipt_reason(REPO, "1476", "9", "fixhead")):
            self.assertIn("Run the pre-close pass", text)
            self.assertIn("tools/x.py:1", text)
            self.assertLess(text.index("Run the pre-close pass"), text.index("tools/x.py:1"))

    # harmonic-forge#1330 sticky-wicket PATCH: one test per branch of the
    # single composer, `_deny_text`. Each asserts the composer and both
    # public wrappers agree.
    BLOCK = "tools/x.py:1"
    IDENT = {"head_sha": "deadbeef", "merge_base_sha": "b", "tree": "t"}

    def _texts(self, head: str) -> list[str]:
        return [hook._deny_text(REPO, "1476", "9", head),
                hook._stale_receipt_message(REPO, "1476", "9", head),
                hook._stale_receipt_reason(REPO, "1476", "9", head)]

    def _receipt_now(self):
        return self.preclose_check.find_receipt(REPO, 1476)

    def _write_cluster(self, entries):
        self._write_history(1476, entries)
        path = self.preclose_check.receipt_path(REPO, 1476)
        data = json.loads(path.read_text())
        data["mechanism_cluster"] = {"pass_sha": entries[-1]["sha"], "epoch": 0,
                                     "mechanisms": ["re-parsing shell text"],
                                     "verdict": None, "comment_url": None}
        path.write_text(json.dumps(data))

    def test_deny_text_a_covered_block_is_the_block_alone(self):
        """(a) Covered head, one pass, no cluster, blocked: exactly close_refusal."""
        import preclose_passes
        self._write_history(1476, [{"sha": "deadbeef", "epoch": 0, "surviving": 1,
                                    "change_identity": self.IDENT,
                                    "hostile_blocking": [self.BLOCK]}])
        expected = preclose_passes.close_refusal(self._receipt_now())
        for text in self._texts("deadbeef"):
            self.assertEqual(text, expected)
            self.assertNotIn("Acceptance replays", text)

    def test_deny_text_an_open_cluster_leads_the_block(self):
        """(b) Open cluster plus block: the cluster route first, then the block."""
        import preclose_passes
        self._write_cluster([{"sha": "deadbeef", "epoch": 0, "surviving": 2,
                              "change_identity": self.IDENT,
                              "hostile_blocking": [self.BLOCK]}])
        route = preclose_passes.CLUSTER_ROUTE.format(
            mechanisms="re-parsing shell text", repo=REPO, issue="1476")
        for text in self._texts("deadbeef"):
            self.assertTrue(text.startswith(route), text[:80])
            self.assertIn(self.BLOCK, text[len(route):])

    def test_open_cluster_at_the_reforge_cap_never_offers_reforge(self):
        """harmonic-forge#1330 post-verdict check: an open cluster in epoch 2
        routes to sticky-wicket without offering the --force --reforge the
        cap would refuse, in refusal() and in the hook deny."""
        import preclose_passes
        self._write_history(1476, [{"sha": "deadbeef", "epoch": 2, "surviving": 2,
                                    "hostile_blocking": []}])
        path = self.preclose_check.receipt_path(REPO, 1476)
        data = json.loads(path.read_text())
        data["mechanism_cluster"] = {"pass_sha": "deadbeef", "epoch": 2,
                                     "mechanisms": ["re-parsing shell text"],
                                     "verdict": None, "comment_url": None}
        path.write_text(json.dumps(data))
        receipt = self._receipt_now()
        refused = preclose_passes.refusal(receipt, "cccc", repo=REPO, issue=1476)
        for text in [refused, *self._texts("cccc")]:
            self.assertIn("sticky-wicket", text)
            self.assertIn(preclose_passes.CLUSTER_ROUTE_REFORGE_AT_CAP, text)
            self.assertNotIn(preclose_passes.CLUSTER_ROUTE_REFORGE, text)

    def test_deny_text_the_pass_cap_leads_the_block(self):
        """(c) Pass cap plus block: the cap text first, then the block."""
        self._write_history(1476, [
            {"sha": "aaaa", "epoch": 0, "surviving": 2, "hostile_blocking": []},
            {"sha": "bbbb", "epoch": 0, "surviving": 1, "hostile_blocking": [self.BLOCK]}])
        for text in self._texts("cccc"):
            self.assertTrue(text.startswith("Blocked: PR #9"), text[:80])
            self.assertLess(text.index("sticky-wicket"), text.index(self.BLOCK))
            self.assertNotIn("Run the pre-close pass", text)

    def test_deny_text_a_moved_head_runs_a_pass_then_names_the_block(self):
        """(d) Moved head plus block: the run-a-pass text, then the block."""
        self._write_history(1476, [{"sha": "deadbeef", "epoch": 0, "surviving": 1,
                                    "hostile_blocking": [self.BLOCK]}])
        for text in self._texts("fixhead"):
            self.assertTrue(text.startswith("Blocked: PR #9"), text[:80])
            self.assertLess(text.index("Run the pre-close pass"), text.index(self.BLOCK))

    def test_deny_text_the_cache_note_comes_after_the_route(self):
        """(e) Cap or cluster with a cache-note-eligible entry: the note is last."""
        cap = [{"sha": "aaaa", "epoch": 0, "surviving": 2, "hostile_blocking": []},
               {"sha": "deadbeef", "epoch": 0, "surviving": 1,
                "change_identity": self.IDENT, "hostile_blocking": [self.BLOCK]}]
        cluster = [{"sha": "deadbeef", "epoch": 0, "surviving": 2,
                    "change_identity": self.IDENT, "hostile_blocking": []}]
        for write, entries in ((self._write_history, cap), (self._write_cluster, cluster)):
            if write == self._write_history:
                write(1476, entries)
            else:
                write(entries)
            for text in self._texts("newhead"):
                with self.subTest(case=len(entries)):
                    self.assertIn("Acceptance replays", text)
                    self.assertLess(text.index("sticky-wicket"), text.index("Acceptance replays"))

    def test_route_text_at_both_caps_never_offers_a_new_branch(self):
        """(f) Epoch 2, both passes with survivors: refusal() and the hook
        deny carry the cap wording, never "'reforge' means a new branch",
        and cap_message still returns STICKY_WICKET for its three callers."""
        import preclose_passes
        entries = [{"sha": "aaaa", "epoch": 2, "surviving": 2, "hostile_blocking": []},
                   {"sha": "bbbb", "epoch": 2, "surviving": 1, "hostile_blocking": []}]
        self._write_history(1476, entries)
        receipt = self._receipt_now()
        refused = preclose_passes.refusal(receipt, "cccc", repo=REPO, issue=1476)
        for text in [refused, *self._texts("cccc")]:
            self.assertIn("re-scope decision", text)
            self.assertNotIn("'reforge' means a new branch", text)
        passes = preclose_passes.current(preclose_passes.history(receipt))
        self.assertIs(preclose_passes.cap_message(passes), preclose_passes.STICKY_WICKET)

    def _close(self, command: str) -> dict:
        with mock.patch.object(hook, "resolve_repo", return_value=REPO), \
             mock.patch.object(hook, "labels_for", return_value={
                 hook.TOOLING_EXCEPTION_LABEL, hook.PRECLOSE_LABEL}), \
             mock.patch("sys.stdin", mock.MagicMock()), \
             mock.patch("json.load", return_value=bash(command)), \
             mock.patch("builtins.print") as printed:
            hook.main()
        return json.loads(printed.call_args[0][0])

    def _assert_close_follows_the_block(self, command: str) -> None:
        self._write_history(1476, [{"sha": "deadbeef", "epoch": 0, "surviving": 1,
                                    "hostile_blocking": ["tools/x.py:1"]}])
        payload = self._close(command)
        output = payload.get("hookSpecificOutput") or {}
        self.assertEqual(output.get("permissionDecision"), "deny")
        self.assertIn("tools/x.py:1", output.get("permissionDecisionReason", ""))
        for entry in ({"sha": "deadbeef", "epoch": 0, "surviving": 1, "hostile_blocking": []},
                      {"sha": "deadbeef", "epoch": 0, "surviving": 1}):
            with self.subTest(entry=entry):
                self._write_history(1476, [entry])
                self.assertEqual(self._close(command), {})

    def test_bare_issue_close_is_refused_by_a_hostile_block(self):
        """harmonic-forge#1330 pass 1 survivor 2: `gh issue close` on a blocked
        receipt is denied; on a clean or legacy receipt it is allowed."""
        self._assert_close_follows_the_block(f"gh issue close 1476 --repo {REPO}")

    def test_api_close_is_refused_by_a_hostile_block(self):
        """harmonic-forge#1330 pass 1 survivor 2: the `gh api` close form too."""
        self._assert_close_follows_the_block(
            f"gh api -X PATCH repos/{REPO}/issues/1476 -f state=closed")

    def test_stale_head_with_unresolved_cluster_routes_before_offering_a_pass(self):
        directory = self.preclose_check.receipt_dir()
        directory.mkdir(parents=True, exist_ok=True)
        self.preclose_check.receipt_path(REPO, 1476).write_text(json.dumps({
            "repo": REPO, "issue": 1476, "reviewed_sha": "old", "refuters": 5,
            "status": "complete", "pass_history": [{
                "sha": "old", "patch_id": "p", "surviving": 2,
                "mechanisms": ["re-parsing shell text"], "epoch": 0,
            }],
            "mechanism_cluster": {"pass_sha": "old", "epoch": 0,
                                  "mechanisms": ["re-parsing shell text"],
                                  "verdict": None, "comment_url": None},
        }))
        message = hook._stale_receipt_message(REPO, "1476", "9", "new-head")
        self.assertIn("sticky-wicket", message)
        self.assertNotIn("Run the pre-close pass", message)



class RedirectDenyText(unittest.TestCase):
    """harmonic-forge#1712: a redirected gh read is still denied, but the text
    names the redirect and the pipe form; every other deny keeps its text.
    AC1 is the design amendment's (operator D79): a syntactic trigger over the
    gate's own segments, conditions 1-5 in `_redirect_only_unprovable`."""

    READ = "gh api repos/o/r/issues/5 --jq .body"
    READS = ("gh api repos/o/r/issues/5 --jq .body > /tmp/x.md",
             "gh api repos/o/r/issues/5 --jq .body 2>/dev/null",
             "gh api repos/o/r/issues/5 --jq .body >> /tmp/x")

    @staticmethod
    def _reason(payload: dict) -> str:
        return (payload.get("hookSpecificOutput") or {}).get("permissionDecisionReason", "")

    @staticmethod
    def _denied(payload: dict) -> bool:
        return (payload.get("hookSpecificOutput") or {}).get("permissionDecision") == "deny"

    def _assert_redirect_text(self, command: str) -> None:
        payload = run_hook(bash(command))
        self.assertTrue(self._denied(payload))
        self.assertIn("shell redirect", self._reason(payload))
        self.assertIn("| tee <path>", self._reason(payload))

    def _assert_mains_text(self, command: str) -> None:
        payload = run_hook(bash(command))
        self.assertTrue(self._denied(payload))
        self.assertNotIn("shell redirect", self._reason(payload))
        self.assertIn("cannot name or prove", self._reason(payload))

    def _assert_all_mains_text(self, *commands: str) -> None:
        for command in commands:
            with self.subTest(command=command):
                self._assert_mains_text(command)

    # AC1: the covered shapes.

    def test_ac1_a_redirected_read_names_the_redirect(self) -> None:
        """The hrse a82f4657 `>` reads, the `2>/dev/null` tick, `>>`, a run of
        digits before `>` and an attached quoted target (pass-1 survivor 7)."""
        for command in (*self.READS, f"{self.READ} >/tmp/a 2>/dev/null",
                        f'{self.READ} >"/tmp/with space"', f"env FOO=1 {self.READ} > /tmp/x",
                        f"{self.READ} > /tmp/x; echo hi"):
            with self.subTest(command=command):
                self._assert_redirect_text(command)

    def test_ac2_the_pipe_form_is_allowed_and_other_denies_keep_their_text(self) -> None:
        self.assertFalse(self._denied(run_hook(bash(f"{self.READ} | tee /tmp/x.md"))))
        self._assert_mains_text("gh api a b c")

    def test_the_advice_once_followed_is_allowed(self) -> None:
        """Reforge pass-1 survivor 1: for each redirect the text names, the shape
        it denies gets this text, and the advised form (the redirect dropped, plus
        `| tee` for a stdout redirect) is allowed. The `2>` case is the hrse
        a82f4657 tick, which a pipe alone never fixed."""
        self.assertIn("drop the redirect (`>`, `>>` or `2>`)", hook.REDIRECT_DENY)
        self.assertIn("to keep stdout in a file, pipe it instead", hook.REDIRECT_DENY)
        for redirect, advised in (("> /tmp/f", f"{self.READ} | tee /tmp/f"),
                                  (">> /tmp/f", f"{self.READ} | tee -a /tmp/f"),
                                  ("2>/dev/null", self.READ)):
            with self.subTest(redirect=redirect):
                self._assert_redirect_text(f"{self.READ} {redirect}")
                self.assertFalse(self._denied(run_hook(bash(advised))))

    # Condition 1: one test per excluded construct.

    def test_condition1_each_excluded_construct_keeps_mains_text(self) -> None:
        read = self.READ
        self._assert_all_mains_text(
            f"{read} > /tmp/x.md  # fetch body",           # `#` (pass-2 survivor 1)
            f"{read} > /tmp/`id`.md",                       # backtick
            f"{read} > /tmp/$(date).md",                    # `$(`
            f"{read} >/dev/null; printf '%s' <(printf x)",  # `<(` (pass-2 survivor 7)
            f"{read} > >(cat)",                             # `>(`
            f"cat <<EOF\nhello\nEOF\n{read} > /tmp/x",      # `<<`
            f"{read} 10>&1",                                # `>&` (pass-2 survivor 5)
            f"{read} >/tmp/x 2>&1",                         # `>&`
            f"{read} > /tmp/x; cat <&3",                    # `<&`
            f"{read} >| /tmp/x",                            # `>|`
            f"{read} > /tmp/x; echo hi &>/dev/null",        # `&>`
            f"{read} > /tmp/a\\ b.md",                      # backslash
        )

    def test_condition1_every_dollar_form_keeps_mains_text(self) -> None:
        """Reforge pass-1 survivors 4, 5: a bare `$` is excluded, so a `>` bash
        passes as an argument inside `${…}`, `$'…'`, `$"…"` or `$[…]` never
        reads as a redirect, and following the advice there is not promised."""
        api = "gh api repos/o/r/issues/5 --jq"
        self._assert_all_mains_text(
            f"{api} ${{x:- >out}}",                         # survivor 4
            f"{api} ${{x:- }} | tee out",                   # survivor 5's advised form
            f"{api} .body $'\\x3e'out",
            f"{api} .body $'a >out'",
            f'{api} .body $"a >out"',
            f"{api} $[1 > 2]",
            f"{api} .body $((1 > 2)) > /tmp/x",
        )

    # Condition 2: shell payloads, wrapped shells, a GH_REPO mention.

    def test_condition2_a_shell_payload_or_wrapped_shell_keeps_mains_text(self) -> None:
        read = self.READ
        self._assert_all_mains_text(
            f"bash -c '{read} > /tmp/x'",                   # pass-1 survivor 4
            "bash -c \"sh -c '" + read + " 2>/dev/null'\"",
            f"bash -lc '{read} > /tmp/x'",                  # pass-2 survivor 3
            f"bash --command '{read} > /tmp/x'",
            f"/bin/bash -c '{read} > /tmp/x'",
            f"dash -c '{read}' > /tmp/x",                   # unwrap_shells differs
            f"echo bash -c 'gh issue close'; {read} > /tmp/x",  # payload not at the head
            f"bash -c 'gh api a b c'; {read} > /tmp/x",     # pass-1 survivor 3
        )

    def test_condition2_a_gh_env_mention_keeps_mains_text(self) -> None:
        self._assert_all_mains_text(
            f'GH_RE""PO=o/r {self.READ} > /tmp/x',
            f"GH_REPO=o/r gh pr merge 5 --squash; {self.READ} > /tmp/x",
            f'export GH_REPO=o/r; bash -c "gh issue close 5"; {self.READ} > /tmp/x.md',  # pass-1 survivor 1
        )

    # Condition 3: every undecided segment is a `gh api` call with a plain tail,
    # and no segment is a decided close or merge.

    def test_condition3_an_undecided_or_gated_neighbour_keeps_mains_text(self) -> None:
        read = f"{self.READ} > /tmp/x.md"
        self._assert_all_mains_text(
            f"gh issue close --repo o/r; {read}",           # pass-1 survivor 2
            f"echo hi; gh issue close --repo o/r; {read}",  # pass-2 survivor 2
            f"gh issue close 5 --repo o/r; {read}",         # pass-1 survivor 5
            f"{read}; gh issue close 5 --repo o/r",
            "gh issue close 5 --repo o/r > out",            # not `gh api`
            "gh issue --help > /tmp/x",                     # not `gh api`, though it strips to a read
        )

    def test_condition3_a_tail_outside_the_closed_set_keeps_mains_text(self) -> None:
        read = self.READ
        self._assert_all_mains_text(
            f"{read} >",                                    # operator ending its segment
            f"{read} 2>",
            f"{read} 2> /tmp/x",                            # `2>` + target is not in the set
            "gh api repos/o/r/issues/5 > /tmp/x --jq .body",  # a non-redirect tail token
            f"{read} > >/tmp/x",                            # a target holding `>`
            f"{read} >>>x",                                 # attached target holding `>` (reforge pass-1 survivor 2)
            f"{read} 2>>>x",
            f"{read} > ''",                                 # empty separated target (reforge pass-1 survivor 3)
            f'{read} >> ""',
        )

    def test_condition3_a_target_holding_another_operator_keeps_mains_text(self) -> None:
        """Reforge pass-2 survivor 1: the target is a positive allowlist of path
        characters, so an input redirect or separator inside it, attached or
        separated, is a tail outside the closed set; the advice was never
        promised there, and the advised form is still denied."""
        read = self.READ
        self._assert_all_mains_text(
            f"{read} >out<input",                           # attached (cross-family)
            f"{read} > out<input",                          # separated
            f"{read} 2>err<input",
        )
        self.assertTrue(self._denied(run_hook(bash(f"{read} <input"))))

    def test_condition3_a_non_gated_mutation_is_not_a_read(self) -> None:
        """Reforge pass-2 survivor 2: D79 condition 3 names a `gh api` read, so a
        non-gated POST (a comment post, by field flag or explicit method) with a
        redirect keeps main's text instead of being called a read."""
        comments = "gh api repos/o/r/issues/5/comments"
        self._assert_all_mains_text(
            f"{comments} -f body=test >out",
            f"{comments} -X POST -f body=test > /tmp/x",
            f"{comments} --input body.json > /tmp/x",
        )
        self._assert_redirect_text(f"{comments} -X GET > /tmp/x")

    # Condition 4: every raw `>` is a stripped tail `>`, plainly placed.

    def test_condition4_the_character_rule_keeps_mains_text(self) -> None:
        read = self.READ
        self._assert_all_mains_text(
            f"{read} '>'out",                               # quoted operator, attached
            f'{read} "2">x',                                # quoted descriptor
            f"{read} \\> /tmp/x",                           # escaped operator
            f"{read} '>out'",                               # pass-1 survivor 6
            "gh api repos/o/r/issues/5 --jq '.a > 1' > /tmp/x",  # `>` in a quoted filter
            f"{read} $'\\x3e' /tmp/x > /tmp/y",             # ANSI-C quoted `>`
            "gh api repos/o/r/issues/5 '>' out > out",
            f"{read} '>' literal >/dev/null",               # pass-2 survivor 4
        )

    # harmonic-forge#1846 AC1: a `>` in a non-`gh` segment no longer keeps
    # main's text; every `gh` segment is still held to conditions 3-5.

    CHAINED = ("git diff origin/main...HEAD > /tmp/x/a.patch && wc -l /tmp/x/a.patch && "
               "gh api repos/vitalharmony/harmonic-forge/issues/1834 --jq .body > /tmp/x/b.md "
               "&& wc -c /tmp/x/b.md")

    def test_ac1_a_read_chained_with_a_non_gh_redirect_names_the_redirect(self) -> None:
        """Test (i): the live #1834 shape, and the case moved from condition 4's
        main-text list, which AC1 requires to name the redirect."""
        for command in (self.CHAINED, f"{self.READ} > /tmp/x; echo a > b"):
            with self.subTest(command=command):
                self._assert_redirect_text(command)

    def test_ac1_a_chained_real_close_keeps_mains_text(self) -> None:
        """Test (ii): a decided close beside the chained read is not a redirect-only deny."""
        self._assert_mains_text(f"{self.CHAINED} && gh issue close 5 -R o/r")

    def test_ac1_a_gh_segment_is_any_token_with_basename_gh(self) -> None:
        """Test (ii-b): `xargs gh …` is a `gh` segment though `_gh_reading`
        reads None for it, so its `>` still keeps main's text."""
        payload = run_hook(bash("gh api repos/o/r/issues/5 --jq .body > /tmp/b.md && "
                                "xargs gh issue close 5 -R o/r > /tmp/c"))
        self.assertTrue(self._denied(payload))
        self.assertNotIn("shell redirect", self._reason(payload))

    def test_ac1_a_foreign_segment_with_a_redirect_keeps_mains_text(self) -> None:
        """Re-scope (Q12 b): a segment `_gh_reading` cannot read and that is not
        literally allowlisted is read as main reads it, so its own `>` keeps
        main's text (pass-1 survivors 1-5 carrying a `>`); a `gha` read is not
        counted twice."""
        read = f"{self.READ} > /tmp/b.md"
        for command in (f"sudo gh issue close 5 -R o/r && git diff > /tmp/a.patch && {read}",
                        f"gh/ issue close 5 -R o/r && git diff > /tmp/a.patch && {read}",
                        f"{read} && xargs gha vh issue close 5 -R o/r > /tmp/c"):
            with self.subTest(command=command):
                self.assertFalse(hook._redirect_only_unprovable(command))
        self.assertTrue(hook._redirect_only_unprovable("gha vh api repos/o/r/issues/5 --jq .body > /tmp/b.md"))

    def test_ac1_allowlisted_segments_name_the_redirect(self) -> None:
        """Re-scope AC1: pass-2 survivors 1, 3 and 6, a `>` in a literal
        `echo`/`cat`/`wc` segment or a `git diff|log|show|status` segment."""
        read = f"{self.READ} > /tmp/b.md"
        for command in (f"echo night > /tmp/a.txt; {read}",
                        f"git log --right-only > /tmp/l.txt && {read}",
                        f"git diff > /tmp/highlight.patch && {read}",
                        f"git diff > /tmp/x/through.patch && {read}",
                        f"git diff > /tmp/gh.patch && {read}",
                        f"{self.READ} > /tmp/gh-cache/b.md && wc -c /tmp/gh-cache/b.md",
                        f"git show HEAD > /tmp/s.txt && cat /tmp/s.txt > /tmp/t.txt && {read}"):
            with self.subTest(command=command):
                self._assert_redirect_text(command)

    def test_ac1_the_allowlist_is_literal(self) -> None:
        """Re-scope AC1: no path, no env prefix, no other first word, and
        `git` only before a literal read-only subcommand."""
        read = f"{self.READ} > /tmp/b.md"
        for command in (f"/usr/bin/git diff > /tmp/a.patch && {read}",
                        f"env git diff > /tmp/a.patch && {read}",
                        f"grep x /tmp/f > /tmp/o && {read}",
                        f"git -C /tmp diff > /tmp/a.patch && {read}",
                        f"git rebase --exec 'gh pr merge 5 -R o/r' main > /tmp/c && {read}",
                        f"git -c alias.x='!gh issue close 5 -R o/r' x > /tmp/c && {read}"):
            with self.subTest(command=command):
                self.assertFalse(hook._redirect_only_unprovable(command))

    def test_ac1_git_status_is_allowlisted(self) -> None:
        """Reforge pass-1 survivor 1 (issuecomment-7665597574): pins `status` in
        the git subcommand allowlist, so `git status > f` beside a read names
        the redirect."""
        self._assert_redirect_text(f"git status > /tmp/s.txt && {self.READ} > /tmp/b.md")

    def test_ac1_a_git_option_that_runs_a_program_or_writes_keeps_mains_text(self) -> None:
        """Reforge pass-1 survivor 3 (issuecomment-7665597574): a git segment
        carrying `--ext-diff`, `--textconv` or `--output`/`-o` (or a `-c` before
        the subcommand) is not allowlisted, so the shape keeps main's text."""
        read = f"{self.READ} > /tmp/b.md"
        for command in (f"git diff --ext-diff > /tmp/a; {read}",
                        f"git log -p --textconv > /tmp/a && {read}",
                        f"git show HEAD --textconv > /tmp/a && {read}",
                        f"git diff --output=/tmp/o.patch > /tmp/a && {read}",
                        f"git diff --output /tmp/o.patch > /tmp/a && {read}",
                        f"git log -o /tmp/o.patch > /tmp/a && {read}",
                        f"git -c diff.external=/tmp/x diff > /tmp/a && {read}"):
            with self.subTest(command=command):
                self._assert_mains_text(command)
                self.assertFalse(hook._redirect_only_unprovable(command))

    def test_ac1_a_foreign_segment_without_a_redirect_reads_as_main(self) -> None:
        """Pitch change 1 (main parity): a non-allowlisted segment holding no `>`
        is skipped as on main, so the read still names the redirect (pass-2
        survivor 2's class); the strict `reads_only` form refuses it."""
        read = f"{self.READ} > /tmp/b.md"
        for command in (f"mkdir -p /tmp/x && {read}", f"cd /tmp && {read}",
                        f"{read} && jq . /tmp/b.md"):
            with self.subTest(command=command):
                self._assert_redirect_text(command)
                self.assertFalse(hook._redirect_only_unprovable(command, reads_only=True))

    # Condition 5: the stripped segment reads decided and not gated.

    def test_condition5_a_close_or_still_undecided_read_keeps_mains_text(self) -> None:
        self._assert_all_mains_text(
            "gh api repos/o/r/issues/5 -X PATCH -f state=closed > out",
            "gh api a b > /tmp/x",
        )

    def test_the_predicate_needs_an_undecided_segment(self) -> None:
        self.assertFalse(hook._redirect_only_unprovable(self.READ))
        self.assertTrue(hook._redirect_only_unprovable(self.READS[0]))

    # Faults: any classifier fault keeps main's text.

    def _main_reason(self, command: str) -> str:
        """`hook.main()` in process on `command`; the deny reason (a deny is asserted)."""
        with mock.patch("sys.stdin", mock.MagicMock()), \
             mock.patch("json.load", return_value=bash(command)), \
             mock.patch("builtins.print") as printed:
            hook.main()
        payload = json.loads(printed.call_args[0][0])
        self.assertTrue(self._denied(payload))
        return self._reason(payload)

    def test_a_redirected_read_with_the_general_text_is_told_to_pipe_to_tee(self) -> None:
        """harmonic-forge#2111: still denied; the text says what to type instead."""
        for command in ('gh api repos/o/r/issues/5 > "$F"',
                        "gh api repos/o/r/issues/5 > f; echo $?",
                        "gh api repos/o/r/issues/5 2>&1 | head"):
            with self.subTest(command=command):
                payload = run_hook(bash(command))
                self.assertTrue(self._denied(payload))
                reason = self._reason(payload)
                self.assertIn("cannot name or prove", reason)
                self.assertIn("| tee <path>", reason)

    def _reason_with_fault(self, fault_when) -> str:
        real = hook.A.classify_argv

        def faulty(argv, env):
            if fault_when(argv):
                raise RuntimeError("injected")
            return real(argv, env)

        with mock.patch.object(hook.A, "classify_argv", side_effect=faulty):
            return self._main_reason(self.READS[0])

    def test_a_classifier_fault_on_the_stripped_reading_keeps_mains_text(self) -> None:
        """Pass-1 survivor 8: the classifier raises only on the stripped argv."""
        reason = self._reason_with_fault(lambda argv: ">" not in argv)
        self.assertIn("cannot name or prove", reason)
        self.assertNotIn("shell redirect", reason)

    def test_a_classifier_fault_on_the_original_reading_keeps_mains_text(self) -> None:
        """Pass-2 survivor 6: the classifier raises only on the original argv,
        which the gate reads as unparseable; that is never redirect evidence."""
        reason = self._reason_with_fault(lambda argv: ">" in argv)
        self.assertIn("cannot name or prove", reason)
        self.assertNotIn("shell redirect", reason)

    def test_a_fault_in_the_text_check_keeps_mains_text(self) -> None:
        with mock.patch.object(hook, "_redirect_tail", side_effect=RuntimeError("boom")):
            reason = self._main_reason(self.READS[0])
        self.assertIn("cannot name or prove", reason)
        self.assertNotIn("shell redirect", reason)

    def test_the_predicate_never_reclassifies_a_rebuilt_command(self) -> None:
        """Change set 1: one gate call (main's), none from the text check."""
        real = hook.find_gated_targets_exempt
        calls: list[str] = []

        def counting(command):
            calls.append(command)
            return real(command)

        with mock.patch.object(hook, "find_gated_targets_exempt", side_effect=counting):
            reason = self._main_reason(self.READS[0])
        self.assertEqual(calls, [self.READS[0]])
        self.assertIn("shell redirect", reason)



class RebaseVerdictAcceptanceTests(unittest.TestCase):
    """harmonic-forge#1756 AC1: the merge gate accepts a hand-resolved head
    through the receipt's `rebase_verdict` while it is bound to the last
    pass, and never once a new pass supersedes it. No git runs: H' is the
    verdict's exact head, so acceptance is decided before any fetch."""

    H, H2, NEXT = "a" * 40, "d" * 40, "e" * 40

    def receipt(self) -> dict:
        identity = {"head_sha": self.H, "merge_base_sha": "b" * 40}
        return {"reviewed_sha": self.H, "status": "complete",
                "pass_history": [{"sha": self.H, "change_identity": identity, "surviving": 0,
                                  "epoch": 0, "hostile_blocking": []}],
                "rebase_verdict": {"sha": self.H2, "pass_sha": self.H,
                                   "change_identity": {"head_sha": self.H2,
                                                       "merge_base_sha": "c" * 40}}}

    def ok(self, receipt: dict, head: str) -> bool:
        """harmonic-forge#1757: the fetch and the merge-base check are stubbed
        (a clone that does not exist, a base check that passes), so only an
        exact head is accepted; `HookMergeBaseTests` runs the real ones."""
        with mock.patch.object(hook, "_receipt", return_value=receipt), \
                mock.patch.object(hook, "_cache_checkout",
                                  return_value=("/nonexistent/clone.git", 1e12)), \
                mock.patch.object(hook, "_base_on_main", return_value=None):
            return hook._preclose_receipt_ok(REPO, "1756", head, "9")

    def test_tc1_the_resolved_head_is_accepted_through_the_verdict(self) -> None:
        self.assertTrue(self.ok(self.receipt(), self.H2))

    def test_tc2_a_pass_recorded_after_the_verdict_makes_it_stale(self) -> None:
        sys.path.insert(0, str(Path(__file__).resolve().parent.parent / "gh"))
        import preclose_passes
        receipt = self.receipt()
        receipt["pass_history"].append({"sha": self.NEXT, "surviving": 0, "epoch": 0,
                                        "change_identity": {"head_sha": self.NEXT,
                                                            "merge_base_sha": "b" * 40},
                                        "hostile_blocking": []})
        # The verdict is still on file (a writer that kept it), but bound to the old pass.
        self.assertFalse(self.ok(receipt, self.H2))
        # And `record`, the real writer of a new pass, drops it.
        fresh = preclose_passes.record(self.receipt(), self.NEXT, None, 0)
        self.assertNotIn("rebase_verdict", fresh)

    def test_a_hostile_block_on_the_last_pass_is_never_cleared_by_a_verdict(self) -> None:
        receipt = self.receipt()
        receipt["pass_history"][-1]["hostile_blocking"] = ["x.py:1"]
        self.assertFalse(self.ok(receipt, self.H2))

    def test_a_verdict_with_no_identity_or_no_pass_binding_is_ignored(self) -> None:
        for broken in ({"sha": self.H2, "pass_sha": self.H},
                       {"sha": self.H2, "change_identity": {"head_sha": self.H2}},
                       "not a dict"):
            with self.subTest(broken=broken):
                receipt = self.receipt()
                receipt["rebase_verdict"] = broken
                self.assertFalse(self.ok(receipt, self.H2))

    def test_the_deny_text_reads_the_verdict_too(self) -> None:
        """`_deny_text`'s own `accepting_entry` read: at the verdict's head,
        with a hostile block on the last pass, the deny is the block alone,
        with no run-a-pass text and no cache-clone fetch. (No writer records
        a verdict on a blocked pass; this is the hook reading any receipt.)"""
        sys.path.insert(0, str(Path(__file__).resolve().parent.parent / "gh"))
        import preclose_passes
        receipt = self.receipt()
        receipt["pass_history"][-1]["hostile_blocking"] = ["x.py:1"]
        with mock.patch.object(hook, "_receipt", return_value=receipt), \
                mock.patch.object(hook, "_cache_checkout", return_value=None) as fetch:
            text = hook._deny_text(REPO, "1756", "9", self.H2)
        self.assertEqual(text, preclose_passes.close_refusal(receipt))
        fetch.assert_not_called()


if __name__ == "__main__":
    unittest.main()
