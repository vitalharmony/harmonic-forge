#!/usr/bin/env python3
"""harmonic-forge#1905: `lane-comment --dry-run` runs every refusal the real
post runs, then stops before the post: no comment, no pitch consume, no afk
record, no belt candidate. It records the precheck receipt the real post
needs; a real post with no live receipt is refused by `_preflight.require`."""
from __future__ import annotations

import contextlib
import io
import os
import sys
import tempfile
import unittest
from pathlib import Path
from unittest.mock import MagicMock, patch

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE))

import post_lane_discussion as P  # noqa: E402

REPO, ISSUE = "vitalharmony/harmonic-forge", 91905
TE = {"tooling-exception"}
HANDOFF = [{"body": "## Handoff\n\n<!-- l1-post v1; kind=handoff; sha=abc; -->"}]
TOOL = str(HERE / "post_lane_discussion.py")


class LaneCommentCase(unittest.TestCase):
    def setUp(self) -> None:
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)
        self.store = self.root / "store"
        self.work = self.root / "work"
        self.work.mkdir()
        self.body = self.work / "note.md"
        self.body.write_text("A note for the thread.\n")
        env = patch.dict(os.environ, {"PRECHECK_GATE_DIR": str(self.store),
                                      "CLAUDE_CODE_SESSION_ID": "sess-1905", "LANE": "1"})
        env.start()
        self.addCleanup(env.stop)
        os.environ.pop("MISE_TASK_NAME", None)

    def receipts(self) -> list[Path]:
        return list(self.store.rglob("*.json")) if self.store.exists() else []

    def run_main(self, args: list[str], *, labels=frozenset({"bug"}), comments=()):
        """P.main() under argv; returns (exit code, stderr, mocks)."""
        mocks = {"comment_body": MagicMock(return_value=("https://example/c#1", 1)),
                 "consume": MagicMock(), "afk": MagicMock(), "belt": MagicMock()}
        err = io.StringIO()
        with patch.object(sys, "argv", [TOOL, *args]), \
                patch.dict(os.environ, {"HF_CALLER_CWD": str(self.work)}), \
                patch.object(P, "apply_project_identity"), \
                patch.object(P, "require_green_ci", return_value=False), \
                patch.object(P, "require_round_approval"), \
                patch.object(P, "issue_labels", return_value=set(labels)), \
                patch.object(P.check_lane3_ready, "fetch_comments", return_value=list(comments)), \
                patch.object(P, "comment_body", mocks["comment_body"]), \
                patch.object(P.pitch_receipt, "consume", mocks["consume"]), \
                patch.object(P, "_afk_toggle", mocks["afk"]), \
                patch.object(P, "belt_candidates", mocks["belt"]), \
                contextlib.redirect_stdout(io.StringIO()), contextlib.redirect_stderr(err):
            try:
                P.main()
                rc = 0
            except SystemExit as exc:
                rc = exc.code
        return rc, err.getvalue(), mocks

    ARGS = ["--repo", REPO, "--issue", str(ISSUE), "--file", "note.md", "--kind", "discussion"]


class DryRun(LaneCommentCase):
    """AC1/AC3: the dry run posts nothing and writes a receipt."""

    def test_dry_run_posts_nothing_and_writes_a_receipt(self) -> None:
        rc, _err, mocks = self.run_main([*self.ARGS, "--dry-run"])
        self.assertEqual(rc, 0)
        mocks["comment_body"].assert_not_called()
        mocks["afk"].record_lane_action.assert_not_called()
        mocks["belt"].record_candidate.assert_not_called()
        self.assertEqual(len(self.receipts()), 1)

    def test_dry_run_never_consumes_the_pitch_receipt(self) -> None:
        with patch.object(P.pitch_receipt, "amendment_refusal", return_value=None):
            rc, _err, mocks = self.run_main([*self.ARGS, "--amendment", "design", "--dry-run"],
                                            labels=TE, comments=HANDOFF)
        self.assertEqual(rc, 0)
        mocks["consume"].assert_not_called()
        mocks["comment_body"].assert_not_called()

    def test_dry_run_runs_the_amendment_refusal(self) -> None:
        rc, _err, mocks = self.run_main([*self.ARGS, "--dry-run"], labels=TE, comments=HANDOFF)
        self.assertIn("--amendment", str(rc))
        mocks["comment_body"].assert_not_called()
        self.assertEqual(self.receipts(), [])


class Backstop(LaneCommentCase):
    """AC3, tool side: no live receipt, no post."""

    def test_real_run_without_a_receipt_is_refused_before_the_post(self) -> None:
        rc, _err, mocks = self.run_main(self.ARGS)
        self.assertIn("no live precheck receipt", str(rc))
        self.assertIn("--kind discussion --dry-run", str(rc))
        mocks["comment_body"].assert_not_called()

    def test_real_run_after_the_dry_run_posts(self) -> None:
        self.assertEqual(self.run_main([*self.ARGS, "--dry-run"])[0], 0)
        rc, _err, mocks = self.run_main(self.ARGS)
        self.assertEqual(rc, 0)
        mocks["comment_body"].assert_called_once()

    def test_a_changed_sidecar_map_needs_a_new_dry_run(self) -> None:
        sidecar = self.work / "note.results.json"
        sidecar.write_text('{"TC1": "pass"}\n')
        self.assertEqual(self.run_main([*self.ARGS, "--dry-run"])[0], 0)
        sidecar.write_text('{"TC1": "fail"}\n')
        rc, _err, mocks = self.run_main(self.ARGS)
        self.assertIn("no live precheck receipt", str(rc))
        mocks["comment_body"].assert_not_called()

    def test_the_receipt_is_bound_to_the_resolved_repo(self) -> None:
        a = P.receipt_extra("o/a", None, None)
        self.assertNotEqual(a, P.receipt_extra("o/b", None, None))
        self.assertIn("results=absent", a)


if __name__ == "__main__":
    unittest.main()
