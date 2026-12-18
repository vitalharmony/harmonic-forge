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
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parent))

import block_data_migration_close as mig  # noqa: E402
import block_missing_preclose_inspection as pre  # noqa: E402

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
