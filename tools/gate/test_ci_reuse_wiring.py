#!/usr/bin/env python3
"""CI skips the full check only for a push whose exact code already passed.

harmonic-forge#2146: each green run records the tree it tested, and a push to
`main` looks its own tree up. An error, a timeout or no answer runs the full
check, and a red check records nothing.
"""
from __future__ import annotations

import json
import os
import re
import subprocess
import tempfile
import textwrap
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
WORKFLOW = ROOT / ".github" / "workflows" / "ci.yml"
GUARD = "if: steps.reuse.outputs.already_passed != 'true'"
#: Stands in for `gh api <url> --jq <filter>`, with the real filter run by jq.
STUB_GH = """#!/bin/sh
[ -n "$STUB_FAILS" ] && exit 1
echo "$2" > "$STUB_DIR/url"
exec jq -r "$4" "$STUB_DIR/answer.json"
"""


def lines(block: str) -> list[str]:
    """The block's stripped lines, without comment lines."""
    found = (line.strip() for line in block.splitlines())
    return [line for line in found if line and not line.startswith("#")]


class Workflow(unittest.TestCase):
    def setUp(self):
        text = WORKFLOW.read_text(encoding="utf-8")
        head, body = text.split("    steps:\n", 1)
        self.head = lines(head)
        self.raw = body.split("      - ")[1:]
        self.steps = [lines(step) for step in self.raw]

    def index(self, needle: str) -> int:
        found = [i for i, step in enumerate(self.steps) if any(needle in line for line in step)]
        self.assertEqual(len(found), 1, needle)
        return found[0]

    def step(self, needle: str) -> list[str]:
        return self.steps[self.index(needle)]

    def script(self, needle: str) -> str:
        """The step's `run: |` block, as the runner's shell gets it."""
        block = re.search(r"run: \|\n((?:          .*\n)+)", self.raw[self.index(needle)])
        self.assertIsNotNone(block, needle)
        return textwrap.dedent(block.group(1))


class Wiring(Workflow):
    def test_the_workflow_runs_on_every_pull_request_and_on_main(self):
        self.assertEqual(self.head[self.head.index("on:"):self.head.index("permissions:")],
                         ["on:", "pull_request:", "push:", "branches: [main]"])

    def test_the_token_can_only_read(self):
        self.assertEqual(self.head[self.head.index("permissions:"):self.head.index("jobs:")],
                         ["permissions:", "contents: read", "actions: read"])

    def test_the_job_itself_has_no_condition(self):
        self.assertEqual(self.head[self.head.index("jobs:"):],
                         ["jobs:", "verify:", "name: verify", "runs-on: ubuntu-latest"])

    def test_the_steps_are_exactly_these_in_this_order(self):
        order = [self.index(needle) for needle in (
            "actions/checkout@", "id: reuse", "jdx/mise-action@", "mise run ci-check",
            "name: Keep the code checks' log lines", "id: tested", "name: Record the tested tree")]
        self.assertEqual(order, list(range(len(self.steps))))

    def test_the_question_is_asked_on_a_push_only(self):
        self.assertIn("if: github.event_name == 'push'", self.step("id: reuse"))

    def test_an_error_or_a_timeout_cannot_fail_or_hold_the_job(self):
        step = self.step("id: reuse")
        self.assertIn("continue-on-error: true", step)
        self.assertIn("timeout-minutes: 2", step)

    def test_the_question_can_reach_github(self):
        # Without the token every lookup fails quietly, and `main` re-tests everything.
        step = self.step("id: reuse")
        self.assertEqual(step[step.index("shell: bash"):step.index("run: |")],
                         ["shell: bash", "env:", "GH_TOKEN: ${{ github.token }}"])

    def test_the_full_check_is_skipped_only_on_a_yes_and_its_failure_counts(self):
        self.assertEqual(self.step("jdx/mise-action@"), ["uses: jdx/mise-action@v4", GUARD])
        self.assertEqual(self.step("mise run ci-check"), [
            "run: mise run ci-check", GUARD, "env:",
            "CODE_CHECK_LOG: ${{ runner.temp }}/code-check-log.jsonl"])

    def test_a_failed_check_still_uploads_its_log_line_and_the_upload_cannot_fail_the_job(self):
        # harmonic-forge#2283
        step = self.step("name: Keep the code checks' log lines")
        uses = [line for line in step if line.startswith("uses:")]
        self.assertRegex(uses[0], r"^uses: actions/upload-artifact@[0-9a-f]{40} # v[0-9.]+$")
        self.assertEqual([line for line in step if line not in uses][1:], [
            "if: always()", "continue-on-error: true", "timeout-minutes: 2", "with:",
            "name: code-check-log", "path: ${{ runner.temp }}/code-check-log.jsonl",
            "if-no-files-found: ignore", "retention-days: 30"])

    def test_only_a_passed_full_check_is_recorded(self):
        # An `if:` with no status function also needs every earlier step to have succeeded.
        self.assertEqual(self.step("id: tested")[:5], [
            "name: Name the tested tree", "id: tested", GUARD, "continue-on-error: true",
            "shell: bash"])

    def test_the_record_is_named_for_the_tested_tree(self):
        step = self.step("name: Record the tested tree")
        uses = [line for line in step if line.startswith("uses:")]
        self.assertRegex(uses[0], r"^uses: actions/upload-artifact@[0-9a-f]{40} # v[0-9.]+$")
        self.assertEqual([line for line in step if line not in uses], [
            "name: Record the tested tree", "if: steps.tested.outputs.tree != ''",
            "continue-on-error: true", "timeout-minutes: 2", "with:",
            "name: verified-tree-${{ steps.tested.outputs.tree }}",
            "path: ${{ runner.temp }}/verified-tree", "retention-days: 14", "overwrite: true"])


class Scripts(Workflow):
    def setUp(self):
        super().setUp()
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        self.dir = Path(folder.name)
        self.output = self.dir / "output"
        self.output.touch()
        stub = self.dir / "gh"
        stub.write_text(STUB_GH, encoding="utf-8")
        stub.chmod(0o755)
        self.tree = subprocess.run(["git", "rev-parse", "HEAD^{tree}"], cwd=ROOT, text=True,
                                   capture_output=True, check=True).stdout.strip()

    def run_script(self, needle: str, **extra: str) -> subprocess.CompletedProcess:
        env = {"PATH": f"{self.dir}:{os.environ['PATH']}", "STUB_DIR": str(self.dir),
               "GITHUB_REPOSITORY": "o/r", "GITHUB_SERVER_URL": "https://github.com",
               "GITHUB_OUTPUT": str(self.output), "RUNNER_TEMP": str(self.dir), **extra}
        return subprocess.run(["bash", "--noprofile", "--norc", "-eo", "pipefail", "-c",
                               self.script(needle)], cwd=ROOT, env=env, text=True,
                              capture_output=True, check=False)

    def ask(self, *artifacts: dict, **extra: str) -> subprocess.CompletedProcess:
        (self.dir / "answer.json").write_text(json.dumps({"artifacts": artifacts}), encoding="utf-8")
        return self.run_script("id: reuse", **extra)

    @staticmethod
    def record(run: int, expired: bool = False, head_repo: int = 1) -> dict:
        return {"expired": expired, "workflow_run": {
            "id": run, "repository_id": 1, "head_repository_id": head_repo}}

    def test_a_record_of_this_tree_answers_yes_and_names_the_run(self):
        done = self.ask(self.record(77))
        self.assertEqual(done.returncode, 0, done.stderr)
        self.assertEqual(self.output.read_text(encoding="utf-8"), "already_passed=true\n")
        self.assertIn("https://github.com/o/r/actions/runs/77", done.stdout)
        self.assertEqual((self.dir / "url").read_text(encoding="utf-8").strip(),
                         f"repos/o/r/actions/artifacts?name=verified-tree-{self.tree}")

    def test_no_usable_record_answers_nothing(self):
        for name, artifacts in (("none", []), ("expired", [self.record(77, expired=True)]),
                                ("from a fork", [self.record(77, head_repo=2)])):
            with self.subTest(name):
                self.assertEqual(self.ask(*artifacts).returncode, 0)
                self.assertEqual(self.output.read_text(encoding="utf-8"), "")

    def test_a_failed_lookup_answers_nothing(self):
        self.assertNotEqual(self.ask(self.record(77), STUB_FAILS="1").returncode, 0)
        self.assertEqual(self.output.read_text(encoding="utf-8"), "")

    def test_the_recorded_tree_is_the_checked_out_one(self):
        done = self.run_script("id: tested")
        self.assertEqual(done.returncode, 0, done.stderr)
        self.assertEqual(self.output.read_text(encoding="utf-8"), f"tree={self.tree}\n")
        self.assertEqual((self.dir / "verified-tree").read_text(encoding="utf-8").strip(), self.tree)


if __name__ == "__main__":
    unittest.main()
