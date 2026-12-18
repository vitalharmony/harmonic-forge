#!/usr/bin/env python3
"""Every REST issue-close shape is a gated target, and denied, in both close hooks (harmonic-forge#1442).

Recognition lives in `gh_argv` (harmonic-forge#1497-#1499), read by
`block_missing_preclose_inspection` and `block_data_migration_close` through
`gh_argv_adapters`. Each shape below gets its own fixture: the target each
hook's finder names, then a deny from each hook's `main()` with every gh read
stubbed. An undecided target (no repo or number) asserts that no read is made.

Kill-checked (harmonic-forge#1442 handoff, Test Cases): the `-X PATCH` fixtures
are flipped by removing the state-key rule, the `--input` rule, the query-key
rule, or (jointly) both placeholder refusals. The unmethoded and `-X POST`
fixtures are covered only by the PATCH-only allowlist rule (`gh_argv.py`,
`_allowlisted`), and carry no kill check of their own.
"""
from __future__ import annotations

import json
import shlex
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parent))

import block_data_migration_close as mig  # noqa: E402
import block_missing_preclose_inspection as pre  # noqa: E402
import close_gate  # noqa: E402
import gh_argv  # noqa: E402

REPO = "o/r"
PATCH = "gh api -X PATCH repos/o/r/issues/5"
BOUND_PRE = [(REPO, "5", "issue", False)]
BOUND_MIG = [(REPO, "5")]
UNDECIDED_PRE = [(None, "", "issue", False)]
UNDECIDED_MIG = [(None, "")]


def _input_files() -> dict[str, str]:
    root = Path(tempfile.mkdtemp(prefix="rest-close-shapes-"))
    (root / "valid.json").write_text('{"state":"closed"}')
    (root / "invalid.json").write_text("{not json")
    return {"valid": str(root / "valid.json"), "invalid": str(root / "invalid.json"),
            "missing": str(root / "missing.json")}


FILES = _input_files()

#: Shapes 1 and 4: the state key, glued, spaced, or beside a query (kill 1).
STATE_KEY_SHAPES = (f"{PATCH} --field=state=closed", f"{PATCH} --raw-field=state=closed",
                    f"{PATCH} -fstate=closed", f"{PATCH} -Fstate=closed", f"{PATCH} -f state=closed",
                    f"{PATCH} -F state=closed", f"{PATCH} --field state=closed",
                    f"{PATCH} --raw-field state=closed",
                    "gh api -X PATCH 'repos/o/r/issues/5?x=1' -f state=closed")
#: Shape 2: any `--input`, whatever the file holds or whether it exists (kill 2).
INPUT_SHAPES = tuple(f"{PATCH} --input {FILES[k]}" for k in ("valid", "invalid", "missing"))
#: Shape 4: the state carried in the query string alone (kill 3).
QUERY_SHAPES = ("gh api -X PATCH 'repos/o/r/issues/5?state=closed'",)
#: Shape 3: a gh placeholder path, in each of gh's spellings (cli/cli api.go
#: `placeholderRE`: `{owner}`/`{repo}` and `:owner`/`:repo`; pass 1 survivor:
#: the colon spelling was bound as a literal repo). Bare: undecided in both
#: hooks. With an inline GH_REPO: undecided in the preclose hook, which reads no
#: environment, and bound to o/r in the migration hook, which reads the
#: segment's inline environment (kill 4).
PLACEHOLDERS = tuple(f"gh api -X PATCH 'repos/{path}/issues/5' -f state=closed"
                     for path in ("{owner}/{repo}", ":owner/:repo", "o/:repo", ":owner/r", "o/{repo}"))
#: Covered only by the PATCH-only allowlist rule; no kill check.
NON_PATCH_SHAPES = ("gh api repos/o/r/issues/5 -f state=closed",
                    f"gh api repos/o/r/issues/5 --input {FILES['valid']}",
                    "gh api -X POST repos/o/r/issues/5 -f state=closed")


def _no_read(*_args, **_kwargs):
    raise AssertionError("an undecided target must deny before any repo or label read")


def _run(hook, command: str, labels) -> dict:
    """`hook.main()` on one Bash payload, with its repo and label reads stubbed."""
    patches = [mock.patch.object(hook, "labels_for", side_effect=labels),
               mock.patch.object(hook, "_gh", side_effect=_no_read),
               mock.patch("sys.stdin", mock.MagicMock()),
               mock.patch("json.load", return_value={"tool_name": "Bash",
                                                     "tool_input": {"command": command}})]
    if hook is pre:
        patches.append(mock.patch.object(pre, "issues_closed_by_pr", side_effect=_no_read))
    with mock.patch("builtins.print") as printed:
        for patch in patches:
            patch.start()
        try:
            hook.main()
        finally:
            for patch in reversed(patches):
                patch.stop()
    return json.loads(printed.call_args[0][0])


def _pre_labels(repo: str, _issue: str) -> set[str]:
    return {pre.TOOLING_EXCEPTION_LABEL} if repo == REPO else set()


def _mig_labels(repo: str, _issue: str) -> set[str]:
    return {mig.LABEL} if repo == REPO else set()


def _denied(payload: dict) -> bool:
    return (payload.get("hookSpecificOutput") or {}).get("permissionDecision") == "deny"


class BoundShapeTests(unittest.TestCase):
    """Each bound shape names o/r#5 in both hooks and is denied by both."""

    def _assert_bound_and_denied(self, command: str) -> None:
        self.assertEqual(pre.find_gated_targets_exempt(command), BOUND_PRE)
        self.assertEqual(mig.find_close_targets(command), BOUND_MIG)
        self.assertTrue(_denied(_run(pre, command, _pre_labels)))
        self.assertTrue(_denied(_run(mig, command, _mig_labels)))

    def test_state_key_shapes(self) -> None:
        for command in STATE_KEY_SHAPES:
            with self.subTest(command=command):
                self._assert_bound_and_denied(command)

    def test_input_shapes(self) -> None:
        for command in INPUT_SHAPES:
            with self.subTest(command=command):
                self._assert_bound_and_denied(command)

    def test_query_shapes(self) -> None:
        for command in QUERY_SHAPES:
            with self.subTest(command=command):
                self._assert_bound_and_denied(command)

    def test_non_patch_shapes(self) -> None:
        for command in NON_PATCH_SHAPES:
            with self.subTest(command=command):
                self._assert_bound_and_denied(command)


class PlaceholderShapeTests(unittest.TestCase):
    """Shape 3: a placeholder path never passes as not-a-close."""

    def test_bare_placeholder_is_undecided_and_denied_with_no_read(self) -> None:
        for command in PLACEHOLDERS:
            with self.subTest(command=command):
                self.assertEqual(pre.find_gated_targets_exempt(command), UNDECIDED_PRE)
                self.assertEqual(mig.find_close_targets(command), UNDECIDED_MIG)
                self.assertTrue(_denied(_run(pre, command, _no_read)))
                self.assertTrue(_denied(_run(mig, command, _no_read)))

    def test_inline_gh_repo_placeholder_is_denied_in_both_hooks(self) -> None:
        for command in ("GH_REPO=o/r " + placeholder for placeholder in PLACEHOLDERS):
            with self.subTest(command=command):
                self.assertEqual(pre.find_gated_targets_exempt(command), UNDECIDED_PRE)
                self.assertEqual(mig.find_close_targets(command), BOUND_MIG)
                self.assertTrue(_denied(_run(pre, command, _no_read)))
                self.assertTrue(_denied(_run(mig, command, _mig_labels)))


#: harmonic-forge#1982 AC1/AC2 (amended): gh fills an unfilled placeholder from
#: the checkout (owner/repo from its remote, branch from its name), so a
#: mutating call holding one refuses before classification, wherever it sits.
BRANCH_SHAPES = ("gh api -X PATCH 'repos/o/r/issues/{branch}' -f state=closed",
                 "gh api -X PATCH 'repos/o/r/issues/:branch' -f state=closed",
                 "gh api -X PUT 'repos/{owner}/{repo}/{branch}'",
                 "gh api -X PATCH 'repos/{branch}' -f state=closed",
                 "gh api -X PATCH 'repos/o/r/{owner}/5' -f state=closed",
                 "gh api -X PATCH 'https://{branch}' -f state=closed",
                 "gh api -X PATCH 'https://{branch}/x' -f state=closed",
                 "gh api -X POST 'repos/{owner}/{repo}/labels' -f name=x",
                 "gh api -X POST 'repos/{owner}/{repo}//labels' -f name=x",
                 "gh api -X PATCH 'repos/{owner}/{repo}/issues/5' -f state=closed",
                 # The refusal runs before the GraphQL branch (reforge pass 1, finding 2).
                 "gh api -X PATCH '{branch}/graphql' -f 'query=query{viewer{login}}' -f state=closed",
                 # gh fills -F values too (reforge pass 1, finding 1).
                 "gh api graphql -F 'query={owner}'",
                 "gh api graphql -F 'query=mutation{addComment(input:{subjectId:\"X\",body:\":repo\"}){clientMutationId}}'",
                 "gh api -X PATCH repos/o/r/issues/5 -F 'title={branch}'")


class BranchPlaceholderTests(unittest.TestCase):
    """AC1/AC2: every unfilled placeholder refuses in gh_argv, both hooks and the shim."""

    def test_branch_placeholder_refuses_in_the_grammar(self) -> None:
        for command in BRANCH_SHAPES:
            with self.subTest(command=command):
                verdict = gh_argv.decide(shlex.split(command)[1:], {})
                self.assertEqual(verdict.action, "refuse")
                self.assertIn("fills at run time", verdict.reason)

    def test_branch_placeholder_is_denied_by_both_hooks_with_no_read(self) -> None:
        for command in BRANCH_SHAPES:
            with self.subTest(command=command):
                self.assertTrue(_denied(_run(pre, command, _no_read)))
                self.assertTrue(_denied(_run(mig, command, _no_read)))

    def test_branch_placeholder_with_gh_repo_still_refuses(self) -> None:
        """gh errors on {branch} under GH_REPO; the gate refuses whether or not it fills owner/repo."""
        argv = ["api", "-X", "PATCH", "repos/{owner}/{repo}/issues/{branch}", "-f", "state=closed"]
        self.assertEqual(gh_argv.decide(argv, {"GH_REPO": "o/r"}).action, "refuse")
        command = "GH_REPO=o/r gh api -X PATCH 'repos/{owner}/{repo}/issues/{branch}' -f state=closed"
        self.assertTrue(_denied(_run(pre, command, _no_read)))
        self.assertTrue(_denied(_run(mig, command, _no_read)))

    def test_branch_placeholder_is_refused_through_the_shim(self) -> None:
        argv = ["api", "-X", "PATCH", "repos/o/r/issues/{branch}", "-f", "state=closed"]
        with mock.patch.dict("os.environ", {}, clear=False):
            refusal = close_gate.shim_verdict(argv, cwd=".", real_gh="/nonexistent/gh")
        self.assertIsNotNone(refusal)
        self.assertIn("fills at run time", refusal)

    def test_gh_repo_filled_owner_repo_is_classified_normally(self) -> None:
        """AC2 control: with GH_REPO set, owner/repo fill as gh fills them."""
        labels = ["api", "-X", "POST", "repos/{owner}/{repo}/labels", "-f", "name=x"]
        self.assertEqual(gh_argv.decide(labels, {"GH_REPO": "o/r"}).action, "allow")
        close = ["api", "-X", "PATCH", "repos/{owner}/{repo}/issues/5", "-f", "state=closed"]
        self.assertEqual(gh_argv.decide(close, {"GH_REPO": "o/r"}).target.repo, REPO)

    def test_typed_field_placeholder_refuses_with_gh_repo(self) -> None:
        """GH_REPO fills -F values too, from text the author controls."""
        verdict = gh_argv.decide(["api", "graphql", "-F", "query={owner}"], {"GH_REPO": "o/r"})
        self.assertEqual(verdict.action, "refuse")
        self.assertIn("-F value", verdict.reason)

    def test_raw_field_is_not_filled_control(self) -> None:
        """-f values are sent as written, so brace text in a raw query stays a read."""
        self.assertEqual(gh_argv.decide(["api", "graphql", "-f", "query=query{viewer{login}}"], {}).action,
                         "allow")

    def test_fill_does_not_rescan_filled_values(self) -> None:
        """gh posts GH_REPO=o/{branch} to repos/o/{branch}/labels as written; a re-scan would refuse."""
        labels = ["api", "-X", "POST", "repos/{owner}/{repo}/labels", "-f", "name=x"]
        self.assertEqual(gh_argv.decide(labels, {"GH_REPO": "o/{branch}"}).action, "allow")

    def test_fill_is_one_pass_like_gh(self) -> None:
        """A filled value is never re-scanned: `:branch{repo}` keeps `:branch` unfilled.
        A sequential fill would leave `:branchr`, which no longer matches."""
        argv = ["api", "-X", "PATCH", "repos/o/r/issues/:branch{repo}", "-f", "state=closed"]
        verdict = gh_argv.decide(argv, {"GH_REPO": "o/r"})
        self.assertEqual(verdict.action, "refuse")
        self.assertIn("fills at run time", verdict.reason)


class RepoValueTests(unittest.TestCase):
    """AC3, AC5, AC6: a URL or scp-form repository binds as gh binds it, or refuses."""

    def _target_repo(self, argv: list[str], env: dict) -> str:
        verdict = gh_argv.decide(argv, env)
        self.assertEqual(verdict.action, "gate", verdict.reason)
        return verdict.target.repo

    def test_dotgit_url_flag_binds_the_repo(self) -> None:
        self.assertEqual(self._target_repo(["issue", "close", "5", "-R", "https://github.com/o/r.git"], {}), REPO)
        self.assertEqual(mig.find_close_targets("gh issue close 5 -R https://github.com/o/r.git"), BOUND_MIG)

    def test_dotgit_url_gh_repo_binds_the_repo(self) -> None:
        argv = ["api", "-X", "PATCH", "repos/{owner}/{repo}/issues/5", "-f", "state=closed"]
        self.assertEqual(self._target_repo(argv, {"GH_REPO": "https://github.com/o/r.git"}), REPO)
        self.assertEqual(self._target_repo(["issue", "close", "5"], {"GH_REPO": "https://github.com/o/r.git"}), REPO)

    def test_dotgit_url_percent_refuses(self) -> None:
        for argv, env in ((["issue", "close", "5", "-R", "https://github.com/o/%72"], {}),
                          (["issue", "close", "5"], {"GH_REPO": "https://github.com/o/%72"})):
            with self.subTest(argv=argv, env=env):
                self.assertEqual(gh_argv.decide(argv, env).action, "refuse")

    def test_scp_dotgit_flag_binds_the_repo(self) -> None:
        self.assertEqual(self._target_repo(["issue", "close", "5", "-R", "git@github.com:o/r.git"], {}), REPO)

    def test_scp_dotgit_gh_repo_binds_the_repo(self) -> None:
        self.assertEqual(self._target_repo(["issue", "close", "5"], {"GH_REPO": "git@github.com:o/r.git"}), REPO)

    def test_scp_unreadable_values_refuse(self) -> None:
        for value in ("git@github.com:o/r?x", "git@github.com:o/r#x", "git@github.com:o/%72",
                      "git@github.com:o/.git", "git@example.com:o/r.git", "git@github.com:o/r x",
                      "git@github.com:o x/r",
                      # A git@ value holding `://` is still scp to gh (sticky-wicket PATCH).
                      "git@github.com:o/r?x=://", "git@github.com:o/r://"):
            with self.subTest(value=value):
                self.assertEqual(gh_argv.decide(["issue", "close", "5", "-R", value], {}).action, "refuse")

    def test_scp_value_holding_url_marker_is_denied_by_both_hooks(self) -> None:
        """`git@h:o/r?x=://` must not take the URL branch and bind a slug gh never uses."""
        for command in ("gh issue close 5 -R 'git@github.com:o/r?x=://'",
                        "GH_REPO='git@github.com:o/r?x=://' gh api -X PATCH "
                        "'repos/{owner}/{repo}/issues/5' -f state=closed"):
            with self.subTest(command=command):
                self.assertTrue(_denied(_run(pre, command, _no_read)))
                self.assertTrue(_denied(_run(mig, command, _no_read)))

    def test_scp_control_without_git_prefix_binds_literally(self) -> None:
        self.assertEqual(self._target_repo(["issue", "close", "5", "-R", "github.com:o/r"], {}), "github.com:o/r")
        self.assertEqual(self._target_repo(["issue", "close", "5", "-R", "alice@github.com:o/r"], {}),
                         "alice@github.com:o/r")


class ControlTests(unittest.TestCase):
    """The fixtures discriminate: a PATCH with no state key and a plain read are not closes."""

    def test_non_close_calls_are_not_targets(self) -> None:
        for command in ("gh api -X PATCH repos/o/r/issues/5 -f title=x",
                        "gh api 'repos/o/r/issues/5?state=closed'"):
            with self.subTest(command=command):
                self.assertEqual(pre.find_gated_targets_exempt(command), [])
                self.assertEqual(mig.find_close_targets(command), [])
                self.assertFalse(_denied(_run(pre, command, _no_read)))
                self.assertFalse(_denied(_run(mig, command, _no_read)))


if __name__ == "__main__":
    unittest.main()
