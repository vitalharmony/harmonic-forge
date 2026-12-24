#!/usr/bin/env python3
"""harmonic-forge#1905: `post-comment --dry-run` runs every refusal the real
post runs before its POST, posts nothing, and records the precheck receipt the
real post needs; a real post with no live receipt is refused by the tool's own
`_preflight.require` backstop."""
from __future__ import annotations

import contextlib
import io
import os
import sys
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE))

import post_comment  # noqa: E402
import post_lane1_issue  # noqa: E402

REPO, ISSUE = "vitalharmony/harmonic-forge", 91905
TE = {"tooling-exception"}
HANDOFF = [{"body": "## Handoff\n\n<!-- l1-post v1; kind=handoff; sha=abc; -->"}]
TOOL = str(HERE / "post_comment.py")


def _no_gh(*_a, **_k):
    raise AssertionError("a test reached a real gh call")


class DryRunCase(unittest.TestCase):
    def setUp(self) -> None:
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)
        self.store = self.root / "store"
        self.work = self.root / "work"
        self.work.mkdir()
        self.body = self.work / "body.md"
        self.body.write_text("a plain comment\n")
        env = patch.dict(os.environ, {"PRECHECK_GATE_DIR": str(self.store),
                                      "CLAUDE_CODE_SESSION_ID": "sess-1905", "LANE": "1"})
        env.start()
        self.addCleanup(env.stop)
        os.environ.pop("MISE_TASK_NAME", None)

    def receipts(self) -> list[Path]:
        return [p for p in self.store.rglob("*.json") if p.name != "decisions.jsonl"] \
            if self.store.exists() else []

    def run_main(self, args: list[str], *, labels=frozenset({"bug"}), comments=(), mise: bool = False):
        """post_comment.main() under the given argv; returns (rc, stdout, stderr, posted mock)."""
        env = {"HF_CALLER_CWD": str(self.work)}
        if mise:
            env["MISE_TASK_NAME"] = "post-comment"
        out, err = io.StringIO(), io.StringIO()
        with patch.object(sys, "argv", [TOOL, *args]), patch.dict(os.environ, env), \
                patch.object(post_comment, "apply_project_identity"), \
                patch.object(post_comment.subprocess, "run", side_effect=_no_gh), \
                patch.object(post_lane1_issue, "run", side_effect=_no_gh), \
                patch.object(post_lane1_issue, "issue_labels", return_value=set(labels)), \
                patch.object(post_lane1_issue, "issue_comments", return_value=list(comments)), \
                patch.object(post_comment, "post_comment", return_value=0) as posted, \
                contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
            try:
                rc = post_comment.main()
            except SystemExit as exc:
                rc = exc.code
        return rc, out.getvalue(), err.getvalue(), posted


class EveryFaultInOneRun(DryRunCase):
    """harmonic-forge#1452 AC3."""

    def test_a_missing_file_and_the_amendment_route_are_both_named(self) -> None:
        rc, _out, err, posted = self.run_main(["--repo", REPO, "--issue", str(ISSUE), "--file", "gone.md",
                                               "--dry-run"], labels=TE, comments=HANDOFF)
        self.assertIn("File not found", err)
        self.assertIn("is an amendment", str(rc))
        posted.assert_not_called()
        self.assertEqual(self.receipts(), [])


    def test_an_unreadable_file_and_the_amendment_route_are_both_named(self) -> None:
        (self.work / "latin.md").write_bytes(b"\xff\xfe")
        (self.work / "dir").mkdir()
        for name in ("latin.md", "dir"):
            with self.subTest(name=name):
                rc, _out, err, posted = self.run_main(["--repo", REPO, "--issue", str(ISSUE), "--file", name,
                                                       "--dry-run"], labels=TE, comments=HANDOFF)
                self.assertIn("Cannot read", err)
                self.assertIn("is an amendment", str(rc))
                rc, _out, _err, posted = self.run_main(["--repo", REPO, "--issue", str(ISSUE), "--file", name,
                                                        "--dry-run"])
                self.assertEqual(rc, 1)
                posted.assert_not_called()
        self.assertEqual(self.receipts(), [])

    def test_a_missing_file_and_the_repo_override_are_both_named(self) -> None:
        rc, _out, err, _posted = self.run_main(["--repo", REPO, "--issue", str(ISSUE), "--file", "gone.md",
                                                "--repo", "o/other", "--dry-run"], mise=True)
        self.assertEqual(rc, 2)
        self.assertIn("File not found", err)
        self.assertIn("--repo is fixed", err)

    def test_a_refused_body_does_not_hide_the_amendment_route_and_exits_2(self) -> None:
        argv = ["--repo", REPO, "--issue", str(ISSUE), "--body", "x"]
        for labels, comments, part in ((TE, HANDOFF, "is an amendment"), (frozenset({"bug"}), (), "")):
            for extra in (["--dry-run"], []):
                with self.subTest(part=part, extra=extra):
                    rc, _out, err, posted = self.run_main([*argv, *extra], labels=labels, comments=comments,
                                                          mise=True)
                    self.assertEqual(rc, 2)
                    self.assertIn("--body is refused", err)
                    self.assertIn(part, err)
                    posted.assert_not_called()
        self.assertEqual(self.receipts(), [])


class DryRunPostsNothing(DryRunCase):
    """AC1."""

    def test_dry_run_posts_nothing_and_writes_a_receipt(self) -> None:
        rc, out, _err, posted = self.run_main(["--repo", REPO, "--issue", str(ISSUE),
                                               "--file", "body.md", "--dry-run"])
        self.assertEqual(rc, 0)
        posted.assert_not_called()
        self.assertIn("dry run: every refusal passed; nothing posted", out)
        self.assertEqual(len(self.receipts()), 1)

    def test_dry_run_with_a_literal_body_posts_nothing(self) -> None:
        rc, _out, _err, posted = self.run_main(["--repo", REPO, "--issue", str(ISSUE),
                                                "--body", "short", "--dry-run"])
        self.assertEqual(rc, 0)
        posted.assert_not_called()
        self.assertEqual(len(self.receipts()), 1)

    def test_dry_run_runs_the_file_check(self) -> None:
        rc, _out, err, posted = self.run_main(["--repo", REPO, "--issue", str(ISSUE),
                                               "--file", "missing.md", "--dry-run"])
        self.assertEqual(rc, 1)
        self.assertIn("File not found", err)
        posted.assert_not_called()
        self.assertEqual(self.receipts(), [])

    def test_dry_run_runs_the_repo_override_refusal(self) -> None:
        rc, _out, err, posted = self.run_main(["--repo", REPO, "--issue", str(ISSUE), "--file", "body.md",
                                               "--repo", "o/other", "--dry-run"], mise=True)
        self.assertEqual(rc, 2)
        self.assertIn("--repo is fixed by `mise run post-comment`", err)
        posted.assert_not_called()
        self.assertEqual(self.receipts(), [])

    def test_dry_run_prints_the_amendment_route(self) -> None:
        """AC2: on a TE issue with a handoff, the dry run itself prints the route."""
        rc, _out, _err, posted = self.run_main(["--repo", REPO, "--issue", str(ISSUE),
                                                "--file", "body.md", "--dry-run"],
                                               labels=TE, comments=HANDOFF)
        self.assertIn("lane-comment -- --kind discussion --amendment {design,wording}", str(rc))
        posted.assert_not_called()
        self.assertEqual(self.receipts(), [])


class Backstop(DryRunCase):
    """AC2, tool side: no live receipt, no post."""

    ARGS = ["--repo", REPO, "--issue", str(ISSUE), "--file", "body.md"]

    def test_real_run_without_a_receipt_is_refused_naming_the_dry_run(self) -> None:
        rc, _out, err, posted = self.run_main(self.ARGS)
        self.assertEqual(rc, 1)
        posted.assert_not_called()
        self.assertIn("no live precheck receipt", err)
        self.assertIn("--file body.md --dry-run", err)

    def test_real_run_after_the_dry_run_posts(self) -> None:
        self.assertEqual(self.run_main([*self.ARGS, "--dry-run"])[0], 0)
        rc, _out, _err, posted = self.run_main(self.ARGS)
        self.assertEqual(rc, 0)
        posted.assert_called_once()

    def test_a_changed_body_needs_a_new_dry_run(self) -> None:
        self.assertEqual(self.run_main([*self.ARGS, "--dry-run"])[0], 0)
        self.body.write_text("a different comment\n")
        rc, _out, _err, posted = self.run_main(self.ARGS)
        self.assertEqual(rc, 1)
        posted.assert_not_called()

    def test_mise_injected_repo_is_dropped_and_bound_through_extra(self) -> None:
        self.assertEqual(self.run_main([*self.ARGS, "--dry-run"], mise=True)[0], 0)
        rc, _out, err, posted = self.run_main(["--repo", "o/other", *self.ARGS[2:]], mise=True)
        self.assertEqual(rc, 1, err)
        posted.assert_not_called()
        rc, _out, _err, posted = self.run_main(self.ARGS, mise=True)
        self.assertEqual(rc, 0)
        posted.assert_called_once()

    def test_mise_refusal_prints_the_mise_dry_run(self) -> None:
        _rc, _out, err, _posted = self.run_main(self.ARGS, mise=True)
        self.assertIn("mise run post-comment -- --issue 91905 --file body.md --dry-run", err)


class GateArgv(unittest.TestCase):
    def test_drops_only_the_leading_injected_repo_under_mise(self) -> None:
        argv = ["--repo", "o/r", "--issue", "1", "--file", "b.md"]
        with patch.dict(os.environ, {"MISE_TASK_NAME": "post-comment"}):
            self.assertEqual(post_comment.gate_argv(argv), ["--issue", "1", "--file", "b.md"])
        with patch.dict(os.environ, {"MISE_TASK_NAME": "other"}):
            self.assertEqual(post_comment.gate_argv(argv), argv)
        env = {k: v for k, v in os.environ.items() if k != "MISE_TASK_NAME"}
        with patch.dict(os.environ, env, clear=True):
            self.assertEqual(post_comment.gate_argv(argv), argv)


if __name__ == "__main__":
    unittest.main()
