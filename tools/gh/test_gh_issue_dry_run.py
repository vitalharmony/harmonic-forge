"""harmonic-forge#1879: `gh_issue.py --dry-run` names every filing defect in one
run and creates nothing. The harness is `test_gh_issue_handoff_file`'s, so no
test makes a live gh or git call.
"""
from __future__ import annotations

import os
import sys
import unittest
from pathlib import Path
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parent))
import test_gh_issue_handoff_file as handoff_tests
from test_gh_call_guard import setUpModule  # noqa: F401

gh_issue = handoff_tests.gh_issue
FORGE = handoff_tests.FORGE
Harness = handoff_tests.Harness

LABEL_RULE = "the body declares Tooling Exception"
BLOCKED_BY = "--blocked-by applies only to"


class DryRun(Harness):
    def plain(self, *extra: str, drop: tuple[str, ...] = ()) -> list[str]:
        argv = self.argv(drop=("--handoff-file", "--plan-first", *drop))
        return [*argv, "--dry-run", *extra]

    def body(self, text: str) -> None:
        self.body_path.write_text(text, encoding="utf-8")

    def defects(self, code, err: str) -> list[str]:
        """The defect lines of a refused dry run, which created nothing."""
        self.assertEqual(code, 2, err)
        self.mocks["create_issue"].assert_not_called()
        self.assertEqual(self.l1_calls, [])
        self.assertEqual(self.owed(), [])
        self.assertNotIn("Traceback", err)
        return [line for line in err.splitlines() if line.startswith("[GH] defect: ")]

    def assert_one_each(self, lines: list[str], *needles: str) -> None:
        self.assertEqual(len(lines), len(needles), "\n".join(lines))
        for needle in needles:
            self.assertEqual(sum(needle in line for line in lines), 1,
                             f"{needle!r} in:\n" + "\n".join(lines))


class EveryDefectInOneRun(DryRun):
    def test_tc1_arguments_milestone_label_rule_and_board_fields(self):
        self.body("This is a Tooling Exception.\n")
        code, out, err = self.run_main(self.plain(
            "--labels", "feature", "--blocked-by", f"{FORGE}#1",
            drop=("--milestone", "--tier", "--theme", "--venture", "--labels")))
        self.assert_one_each(self.defects(code, err), BLOCKED_BY, "--milestone is required",
                             LABEL_RULE, "--tier is required", "--theme is required",
                             "--venture is required")
        self.assertNotIn("dry run clean", out)

    def test_tc2_a_second_repo_under_mise_is_a_defect(self):
        with patch.dict(os.environ, {"MISE_TASK_NAME": "gh-new-issue"}):
            code, _, err = self.run_main(self.plain("--repo", FORGE, "--blocked-by",
                                                    f"{FORGE}#1"))
        self.assert_one_each(self.defects(code, err), "a second --repo", BLOCKED_BY)

    def test_tc3_a_clean_plain_dry_run_files_nothing_and_writes_no_receipt(self):
        with patch.object(gh_issue._preflight, "record") as record:
            code, out, err = self.run_main(self.plain())
        self.assertEqual(code, 0, err)
        self.assertIn("dry run clean", out)
        self.assertIn("without --dry-run to file.", out)
        self.assertNotIn("hand off", out)
        record.assert_not_called()
        self.mocks["create_issue"].assert_not_called()

    def test_tc4_one_argument_and_two_handoff_defects_write_no_receipt(self):
        self.handoff_path.write_text(
            handoff_tests.handoff(extra="See ISSUE_NUMBER for more.\n"), encoding="utf-8")
        with patch.object(gh_issue._preflight, "record") as record:
            code, _, err = self.run_main(self.argv("--dry-run", "--blocked-by", f"{FORGE}#1",
                                                   drop=("--theme",)))
        lines = self.defects(code, err)
        self.assertEqual(len(lines), 3, err)
        self.assertEqual(sum("handoff would be refused" in line for line in lines), 2, err)
        record.assert_not_called()

    def test_tc5_an_unknown_milestone_is_one_defect_never_called_parking(self):
        code, _, err = self.run_main(self.argv("--dry-run", "--milestone", "9.9"))
        self.assert_one_each(self.defects(code, err), "is not an open milestone")
        self.assertNotIn("parking", err)

    def test_tc5_a_missing_plan_first_is_one_defect(self):
        code, _, err = self.run_main(self.argv("--dry-run", drop=("--plan-first",)))
        self.assert_one_each(self.defects(code, err), "--handoff-file requires --plan-first")

    def test_tc6_an_exception_on_a_parking_milestone_is_one_defect(self):
        code, _, err = self.run_main(self.plain(
            "--milestone", "Later", "--parent", "none",
            "--handoff-exception", "deferred-design-record",
            "--handoff-exception-reason", "a design record", drop=("--milestone",)))
        self.assert_one_each(self.defects(code, err), "is a parking milestone")

    def test_tc7_a_missing_title_and_milestone_are_two_defects(self):
        code, _, err = self.run_main(self.plain(drop=("--title", "--milestone")))
        self.assert_one_each(self.defects(code, err), "--title is required",
                             "--milestone is required")
        self.assertNotIn("parking", err)
        self.mocks["find_prior_owners"].assert_not_called()

    def test_tc8_stdin_body_with_a_handoff_file_is_never_read(self):
        class Unread:
            def read(self, *_):
                raise AssertionError("stdin was read")
        with patch.object(sys, "stdin", Unread()):
            code, _, err = self.run_main(self.argv("--dry-run", "--body-file", "-"))
        self.assert_one_each(self.defects(code, err), "not stdin")
        self.assertNotIn("did not finish", err)

    def test_an_unreadable_body_is_one_defect_beside_another(self):
        code, _, err = self.run_main(self.plain("--body-file", str(self.tmp / "absent.md"),
                                                "--blocked-by", f"{FORGE}#1"))
        self.assert_one_each(self.defects(code, err), "cannot read --body-file", BLOCKED_BY)

    def test_a_prior_owner_is_a_defect_beside_another(self):
        self.mocks["find_prior_owners"].return_value = [(7, "open", "An older one")]
        code, _, err = self.run_main(self.plain("--blocked-by", f"{FORGE}#1"))
        self.assert_one_each(self.defects(code, err), "R-0397", BLOCKED_BY)


class ACheckThatCouldNotRunIsNotClean(DryRun):
    def unfinished(self, code, out: str, err: str, needle: str) -> None:
        lines = self.defects(code, err)
        self.assert_one_each(lines, BLOCKED_BY)
        self.assertIn("did not finish", err)
        self.assertIn(needle, err)
        self.assertNotIn("dry run clean", out)

    def test_tc9_a_failed_milestone_read(self):
        self.mocks["fetch_milestones"].side_effect = SystemExit("milestone read failed")
        code, out, err = self.run_main(self.plain("--blocked-by", f"{FORGE}#1"))
        self.unfinished(code, out, err, "milestone read failed")

    def test_tc9_an_unregistered_repo(self):
        self.mocks["apply_project_identity"].side_effect = RuntimeError("not registered")
        code, out, err = self.run_main(self.plain("--blocked-by", f"{FORGE}#1"))
        self.unfinished(code, out, err, "RuntimeError: not registered")

    def test_tc9_a_body_that_is_not_utf8(self):
        self.body_path.write_bytes(b"\xff\xfe bad")
        with patch.dict(os.environ, {"LC_ALL": "C.UTF-8"}):
            code, out, err = self.run_main(self.plain("--blocked-by", f"{FORGE}#1"))
        self.unfinished(code, out, err, "UnicodeDecodeError")


class ARealRunIsUnchanged(DryRun):
    def test_the_first_refusal_stops_the_filing(self):
        self.body("This is a Tooling Exception.\n")
        argv = [a for a in self.plain("--blocked-by", f"{FORGE}#1") if a != "--dry-run"]
        code, _, err = self.run_main(argv)
        self.assert_refused_before_creation(code, err, BLOCKED_BY)
        self.assertNotIn(LABEL_RULE, err)
        self.assertNotIn("[GH] defect", err)

    def test_defer_existing_refuses_dry_run_at_once(self):
        code, _, err = self.run_main(["--repo", FORGE, "--defer-existing", "5", "--dry-run"])
        self.assert_refused_before_creation(code, err, "--defer-existing files nothing")


if __name__ == "__main__":
    unittest.main()
