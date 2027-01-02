"""`mise.toml` is valid TOML (harmonic-forge#433).

The failure this guards is **a test task reporting success without running**.
A `[tasks.*]` description containing an unescaped `"` inside a double-quoted
TOML string makes mise fail at config-parse time, so `mise run <anything>`
never executes — and in a combined pipeline the surrounding commands' output
makes the run look green. That happened live in this issue: `mise run
scripts-test` "passed" while mise had refused to parse the file at all.

The hrse half of this issue carries the identical guard; the defect is
per-repo because each repo has its own `mise.toml`.
"""
from __future__ import annotations

import re
import tomllib
import unittest
from pathlib import Path

_MISE_TOML = Path(__file__).resolve().parents[2] / "mise.toml"


class MiseTomlParsesTests(unittest.TestCase):
    def test_mise_toml_is_valid_toml(self):
        try:
            tomllib.loads(_MISE_TOML.read_text(encoding="utf-8"))
        except tomllib.TOMLDecodeError as exc:
            self.fail(f"{_MISE_TOML} is not valid TOML — every `mise run` "
                      f"would fail at config-parse time: {exc}")

    def test_the_guard_can_actually_fail(self):
        """A guard that cannot fire is the same class of defect it guards.

        This is the real bug's shape: an unescaped `"` inside a
        double-quoted description.
        """
        bad = '[tasks.x]\ndescription = "Exits 1 only on "work that exists nowhere else"."\n'
        with self.assertRaises(tomllib.TOMLDecodeError):
            tomllib.loads(bad)


class PrecheckWiringTests(unittest.TestCase):
    """harmonic-forge#1761: the static gates run before the lock, slot and suite."""

    STEPS = (
        "python3 tools/registry/effects.py validate",
        "python3 tools/rules/check_test_main_last.py",
        "python3 tools/rules/hardcode_scan.py --check",
        "python3 tools/rules/check_gh_recognizers.py",
        "python3 tools/registry/contracts.py --check",
        "python3 tools/registry/pieces.py validate",
        # harmonic-forge#2204: the generated hook lists.
        "test ! -f tools/registry/generate_lists.py || python3 tools/registry/generate_lists.py --check",
        # harmonic-forge#2205: no protection weakened without an approval.
        "test ! -f tools/registry/check_protections.py || python3 tools/registry/check_protections.py --offline",
        # harmonic-forge#1950: the generated-docs gates.
        "test ! -f tools/docs/generate_reference.py || python3 tools/docs/generate_reference.py --check",
        "test ! -f tools/docs/check_doc_refs.py || python3 tools/docs/check_doc_refs.py",
        # harmonic-forge#2251: the size-analysis gate.
        "test ! -f tools/rules/check_file_size.py || python3 tools/rules/check_file_size.py",
        # harmonic-forge#2283: import cycles and unexplained bypasses.
        "test ! -f tools/rules/check_imports.py || python3 tools/rules/check_imports.py",
        "test ! -f tools/rules/check_bypasses.py || python3 tools/rules/check_bypasses.py",
        # harmonic-forge#2284: copied code.
        "test ! -f tools/rules/check_copies.py || python3 tools/rules/check_copies.py",
        # harmonic-forge#2286: the move-only commit gate.
        "test ! -f tools/refactor/move_only.py || python3 tools/refactor/move_only.py",
        # harmonic-forge#332: the linter.
        "ruff check --no-cache .",
    )

    def setUp(self):
        self.text = _MISE_TOML.read_text(encoding="utf-8")
        self.tasks = tomllib.loads(self.text)["tasks"]

    def test_ci_check_and_check_depend_on_precheck(self):
        for task in ("ci-check", "check"):
            self.assertEqual(self.tasks[task]["depends"], ["precheck"], task)

    def test_each_step_appears_once_and_in_order_in_precheck(self):
        run = self.tasks["precheck"]["run"]
        # Once on the check path: precheck holds it and check/ci-check never
        # repeat it. harmonic-forge#1950: the docs gate is also its own
        # `docs-check` task, the operator's direct run of the same command.
        check_path = "\n".join(self.tasks[t]["run"] for t in ("precheck", "check", "ci-check"))
        # harmonic-forge#332: a failure message may name its command, which is not a second run of it.
        check_path = re.sub(r'echo "\[PRECHECK\] FAILED:[^"]*"', "", check_path)
        for step in self.STEPS:
            self.assertEqual(check_path.count(step), 1, step)
            self.assertIn(step, run)
        self.assertEqual(self.tasks["docs-check"]["run"], "python3 tools/docs/generate_reference.py --check")
        positions = [run.index(step) for step in self.STEPS]
        self.assertEqual(positions, sorted(positions))

    def test_every_step_names_itself_on_failure(self):
        run = self.tasks["precheck"]["run"]
        for step in self.STEPS:
            line = next(line for line in run.splitlines() if step in line)
            name = step.split("/")[-1]
            self.assertIn(f"[PRECHECK] FAILED: {name}; the full check did not run", line)


if __name__ == "__main__":
    unittest.main()
