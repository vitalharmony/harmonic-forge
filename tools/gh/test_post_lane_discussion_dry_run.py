#!/usr/bin/env python3
"""harmonic-forge#1920: `lane-comment --dry-run` runs every refusal the real
post runs, posts nothing, changes no state but its own receipt, and a real post
with no live receipt is refused by the tool's `_preflight.require` backstop."""
from __future__ import annotations

import contextlib
import io
import json
import os
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE))

import post_lane_discussion as pld  # noqa: E402

REPO, ISSUE = "vitalharmony/harmonic-forge", 91920
TE = {"tooling-exception"}
HANDOFF = [{"body": "## Handoff\n\n<!-- l1-post v1; kind=handoff; sha=abc; -->"}]
TOOL = str(HERE / "post_lane_discussion.py")


class DryRunCase(unittest.TestCase):
    def setUp(self) -> None:
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name).resolve()
        self.store = self.root / "store"
        self.work = self.root / "work"
        self.work.mkdir()
        (self.work / "body.md").write_text("a plain comment\n")
        env = patch.dict(os.environ, {"PRECHECK_GATE_DIR": str(self.store),
                                      "CLAUDE_CODE_SESSION_ID": "sess-1920", "LANE": "1"})
        env.start()
        self.addCleanup(env.stop)
        for key in ("MISE_TASK_NAME", "LANE_TRANSPORT_CALLER_ROOT"):
            os.environ.pop(key, None)

    def receipts(self) -> list[Path]:
        return [p for p in self.store.rglob("*.json") if p.name != "decisions.jsonl"] \
            if self.store.exists() else []

    def run_main(self, *args: str, labels=frozenset({"bug"}), comments=(), mise: bool = False,
                 amendment_refusal=None, repo: str = REPO,
                 artifact: str | None = None, refusing: str | None = None):
        """main() under the given arguments. The effects are mocks on `self`.
        `refusing` names one check that refuses."""
        env = {"HF_CALLER_CWD": str(self.work)}
        if mise:
            env["MISE_TASK_NAME"] = "lane-comment"
        out, err = io.StringIO(), io.StringIO()
        kind = patch.object(pld, "lane3_artifact", return_value=artifact) if artifact \
            else contextlib.nullcontext()
        refuse = patch.object(pld, refusing, side_effect=SystemExit(f"refused by {refusing}")) \
            if refusing else contextlib.nullcontext()
        with patch.object(sys, "argv", [TOOL, "--issue", str(ISSUE), *args]), \
                patch.dict(os.environ, env), kind, \
                patch.object(pld, "apply_project_identity"), \
                patch.object(pld, "resolve_repo", return_value=repo), \
                patch.object(pld, "require_green_ci", return_value=False), \
                patch.object(pld, "require_round_approval"), \
                patch.object(pld, "issue_labels", return_value=set(labels)), \
                patch.object(pld.check_lane3_ready, "fetch_comments", return_value=list(comments)), \
                patch.object(pld.pitch_receipt, "amendment_refusal", return_value=amendment_refusal), \
                patch.object(pld, "comment_body", return_value=("https://example/1", 1)) as self.posted, \
                patch.object(pld.pitch_receipt, "consume") as self.consumed, \
                patch.object(pld, "_afk_toggle") as self.afk, \
                patch.object(pld, "candidate_store") as self.candidates, refuse, \
                contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
            try:
                pld.main()
                rc = 0
            except SystemExit as exc:
                rc = exc.code
        return rc, out.getvalue(), err.getvalue()

    def assert_no_effect(self) -> None:
        self.posted.assert_not_called()
        self.consumed.assert_not_called()
        self.afk.record_lane_action.assert_not_called()
        self.candidates.record_candidate.assert_not_called()


class DryRun(DryRunCase):
    def test_a_dry_run_posts_nothing_and_writes_a_receipt(self) -> None:
        rc, out, _err = self.run_main("--file", "body.md", "--dry-run")
        self.assertEqual(rc, 0)
        self.assertIn("dry run: every refusal passed; nothing posted", out)
        self.assert_no_effect()
        self.assertEqual(len(self.receipts()), 1)

    def test_a_dry_run_of_a_design_amendment_changes_no_state(self) -> None:
        rc, _out, _err = self.run_main("--file", "body.md", "--amendment", "design", "--dry-run",
                                       labels=TE, comments=HANDOFF)
        self.assertEqual(rc, 0)
        self.assert_no_effect()

    def test_the_real_design_amendment_spends_the_pitch_verdict(self) -> None:
        """The control for the case above: the same call without --dry-run."""
        args = ("--file", "body.md", "--amendment", "design")
        self.run_main(*args, "--dry-run", labels=TE, comments=HANDOFF)
        rc, _out, err = self.run_main(*args, labels=TE, comments=HANDOFF)
        self.assertEqual(rc, 0, err)
        self.consumed.assert_called_once()
        self.candidates.record_candidate.assert_called_once()

    def test_a_dry_run_runs_the_amendment_refusal(self) -> None:
        rc, _out, err = self.run_main("--file", "body.md", "--dry-run", labels=TE, comments=HANDOFF,
                                      amendment_refusal="declare --amendment")
        self.assertNotEqual(rc, 0)
        self.assertIn("declare --amendment", f"{rc}{err}")
        self.assert_no_effect()
        self.assertEqual(self.receipts(), [])

    def test_a_dry_run_runs_the_spec_checks_that_come_last(self) -> None:
        (self.work / "spec.md").write_text("## Lane 3 Test Spec\n\nno block here\n")
        with patch.object(pld, "require_write_tier"), patch.object(pld, "require_ae_by_name"), \
                patch.object(pld, "validate_kind"), patch.object(pld, "validate_lead"):
            rc, _out, err = self.run_main("--file", "spec.md", "--dry-run", artifact="spec")
        self.assertNotEqual(rc, 0)
        self.assertIn("lane3-spec", f"{rc}{err}")
        self.assertEqual(self.receipts(), [])

    def test_a_dry_run_reaches_each_refusal_the_fixture_mocks(self) -> None:
        (self.work / "spec.md").write_text("## Lane 3 Test Spec\n\nno block here\n")
        for name, artifact in (("require_green_ci", None), ("require_round_approval", None),
                               ("require_write_tier", "spec"), ("require_ae_by_name", "spec")):
            with self.subTest(name), \
                    patch.object(pld, "require_write_tier"), patch.object(pld, "require_ae_by_name"), \
                    patch.object(pld, "require_spec_structure"), \
                    patch.object(pld, "validate_kind"), patch.object(pld, "validate_lead"):
                rc, _out, _err = self.run_main("--file", "spec.md", "--dry-run",
                                               artifact=artifact, refusing=name)
                self.assertEqual(rc, f"refused by {name}")
                self.assert_no_effect()
                self.assertEqual(self.receipts(), [])

    def test_a_missing_file_is_refused(self) -> None:
        rc, _out, _err = self.run_main("--file", "gone.md", "--dry-run")
        self.assertIn("--file not found", str(rc))
        self.assertEqual(self.receipts(), [])


class Backstop(DryRunCase):
    ARGS = ("--file", "body.md")

    def test_a_real_post_with_no_receipt_is_refused_naming_the_dry_run(self) -> None:
        rc, _out, err = self.run_main(*self.ARGS)
        self.assertNotEqual(rc, 0)
        text = f"{rc}{err}"
        self.assertIn("no live precheck receipt", text)
        self.assertIn(f"python3 {TOOL} --issue {ISSUE} --file body.md --dry-run", text)
        self.assert_no_effect()

    def test_under_mise_the_refusal_names_the_mise_command(self) -> None:
        rc, _out, err = self.run_main(*self.ARGS, mise=True)
        self.assertIn(f"mise run lane-comment -- --issue {ISSUE} --file body.md --dry-run", f"{rc}{err}")

    def test_the_post_goes_out_after_its_dry_run(self) -> None:
        self.run_main(*self.ARGS, "--dry-run")
        rc, _out, err = self.run_main(*self.ARGS)
        self.assertEqual(rc, 0, err)
        self.posted.assert_called_once()

    def assert_needs_a_new_dry_run(self, *args: str, **kw) -> None:
        rc, _out, err = self.run_main(*args, **kw)
        self.assertIn("no live precheck receipt", f"{rc}{err}")
        self.posted.assert_not_called()

    def test_a_changed_body_needs_a_new_dry_run(self) -> None:
        self.run_main(*self.ARGS, "--dry-run")
        (self.work / "body.md").write_text("something else\n")
        self.assert_needs_a_new_dry_run(*self.ARGS)

    def test_another_resolved_repo_needs_a_new_dry_run(self) -> None:
        self.run_main(*self.ARGS, "--dry-run")
        self.assert_needs_a_new_dry_run(*self.ARGS, repo="o/other")

    def test_a_changed_case_map_needs_a_new_dry_run(self) -> None:
        """The map is found beside the body; no argument names it."""
        for name in ("results", "classes"):
            with self.subTest(name=name):
                sidecar = self.work / f"body.{name}.json"
                sidecar.write_text(json.dumps({"TC1": "pass"}))
                self.run_main(*self.ARGS, "--dry-run")
                sidecar.write_text(json.dumps({"TC1": "fail"}))
                self.assert_needs_a_new_dry_run(*self.ARGS)
                self.run_main(*self.ARGS, "--dry-run")
                sidecar.unlink()
                self.assert_needs_a_new_dry_run(*self.ARGS)

    def test_a_body_found_through_the_repo_root_is_bound(self) -> None:
        """With no HF_CALLER_CWD the path stays relative, `resolve_body_path`
        falls back to the repo root, and the arguments show no readable file."""
        root = self.root / "repo"
        (root / "sub").mkdir(parents=True)
        subprocess.run(["git", "init", "-q", str(root)], check=True)
        (root / "note.md").write_text("first\n")
        self.addCleanup(os.chdir, os.getcwd())
        os.chdir(root / "sub")

        def run(*extra: str):
            with patch.object(pld._caller_path, "CONSUMED", None), \
                    patch.object(pld._caller_path, "resolve_args",
                                 side_effect=lambda *_a: os.environ.pop("HF_CALLER_CWD", None)):
                return self.run_main("--file", "note.md", *extra)

        self.assertEqual(run("--dry-run")[0], 0)
        (root / "note.md").write_text("second\n")
        rc, _out, err = run()
        self.assertIn("no live precheck receipt", f"{rc}{err}")
        self.posted.assert_not_called()
        self.assertEqual(run("--dry-run")[0], 0)
        self.assertEqual(run()[0], 0)
        self.posted.assert_called_once()


if __name__ == "__main__":
    unittest.main()
