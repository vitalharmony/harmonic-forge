"""What `gh_issue.py` refuses, reports and does in a fixed order.

Each test here covers a rule that could be removed with every other test still
passing. The harness is `test_gh_issue_handoff_file`'s, so no test makes a live
gh or git call.
"""
from __future__ import annotations

import contextlib
import io
import subprocess
import sys
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parent))
sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "telemetry"))
import emit
import test_gh_issue_handoff_file as handoff_tests
from test_gh_call_guard import setUpModule  # noqa: F401

gh_issue = handoff_tests.gh_issue
FORGE = handoff_tests.FORGE
URL = f"https://github.com/{FORGE}/issues/42"
DEFERRAL = ["--deferral-trigger", "0.4 planning", "--deferral-owner", "operator"]
EXCEPTION = ["--handoff-exception", "deferred-design-record",
             "--handoff-exception-reason", "a design record"]


def _done(stdout: str = "", returncode: int = 0, stderr: str = "") -> subprocess.CompletedProcess:
    return subprocess.CompletedProcess([], returncode, stdout, stderr)


def _quiet(fn, *args):
    """`fn(*args)`, with what it printed: (result, stdout, stderr)."""
    out, err = io.StringIO(), io.StringIO()
    with contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
        result = fn(*args)
    return result, out.getvalue(), err.getvalue()


class Filing(handoff_tests.Harness):
    def plain(self, *extra: str, drop: tuple[str, ...] = ()) -> list[str]:
        """A filing with no --handoff-file."""
        return self.argv(*extra, drop=("--handoff-file", "--plan-first", *drop))

    def order_of(self, *names: str) -> list[str]:
        """The list the named mocks append their own name to when called."""
        seen: list[str] = []
        for name in names:
            mock = self.mocks[name]
            value = mock.return_value
            mock.side_effect = lambda *a, _name=name, _value=value, **k: (seen.append(_name), _value)[1]
        return seen


class ACallThatFails(unittest.TestCase):
    def test_a_gh_that_cannot_start_is_a_failed_comment_post(self):
        with patch("gh_issue_common._run", side_effect=OSError("no such file")):
            result = gh_issue._post_comment(FORGE, 42, "text")
        self.assertEqual(result.returncode, 1)
        self.assertIn("could not start gh: no such file", result.stderr)

    def test_a_failed_creation_returns_no_url(self):
        with patch("gh_issue_common._run", return_value=_done("", 1, "HTTP 422")), \
             patch.object(gh_issue.gh_copy, "filed") as filed:
            url, _, err = _quiet(gh_issue.create_issue, FORGE, "t", "b", ["bug"])
        self.assertIsNone(url)
        self.assertIn("HTTP 422", err)
        filed.assert_not_called()

    def test_an_unreadable_board_field_list_gives_no_context(self):
        def board(cmd, check=True, owner=None):
            return _done('{"id": "PVT_1"}') if "view" in cmd else _done("", 1, "HTTP 502")
        with patch("gh_issue_board._rest_fields", return_value=None), \
             patch("gh_issue_common._run_board", side_effect=board):
            context, _, err = _quiet(gh_issue._fetch_project_context, "vitalharmony", "3", ["Tier"])
        self.assertIsNone(context)
        self.assertIn("field-list failed", err)

    def test_a_rejected_escape_event_is_reported(self):
        with patch.object(emit, "emit", return_value={"rejected": 1}):
            _, _, err = _quiet(gh_issue._record_escape, FORGE, 42, "F1230")
        self.assertIn("escape-of: not recorded", err)
        self.assertIn("rejected: 1", err)

    def test_an_accepted_escape_event_prints_nothing(self):
        with patch.object(emit, "emit", return_value={"written": 1, "rejected": 0}):
            _, _, err = _quiet(gh_issue._record_escape, FORGE, 42, "F1230")
        self.assertEqual(err, "")


class DeferringAnExistingIssue(unittest.TestCase):
    ARGS = {"repo": FORGE, "defer_existing": 42, "deferral_trigger": "t", "deferral_owner": "o",
            "handoff_exception": "awaiting-ui-grant", "handoff_exception_reason": "r"}

    def _defer(self, mode, *answers):
        """`mode` run with `gh` giving `answers` in order; a further call fails the test."""
        with patch("gh_issue_common._run", side_effect=list(answers)), \
             patch("gh_issue_deferral.fetch_milestones", return_value={"0.3": 1, "Later": 2}) as milestones, \
             patch("gh_issue_common._post_comment", return_value=_done("{}")) as post, \
             patch("gh_issue.handoff_owed.discharge", return_value=1) as discharge:
            code, _, err = _quiet(mode, SimpleNamespace(**self.ARGS))
        post.assert_not_called()
        discharge.assert_not_called()
        return code, err, milestones

    def test_an_issue_that_cannot_be_read_is_refused_in_both_modes(self):
        for mode in (gh_issue._defer_existing, gh_issue._defer_existing_ui):
            for answer in (_done("", 1, "HTTP 404"), _done("", 0)):
                with self.subTest(mode=mode.__name__, returncode=answer.returncode):
                    code, err, milestones = self._defer(mode, answer)
                    self.assertEqual(code, 1)
                    self.assertIn(f"cannot read {FORGE}#42", err)
                    milestones.assert_not_called()

    def test_unreadable_comments_are_refused_so_a_deferral_is_never_posted_twice(self):
        code, err, _ = self._defer(gh_issue._defer_existing, _done(f"{URL}\tLater\n"),
                                   _done("", 1, "HTTP 502"))
        self.assertEqual(code, 1)
        self.assertIn("cannot read the comments", err)


class TheHandoffStep(unittest.TestCase):
    def test_a_failed_fetch_of_main_is_refused(self):
        """The stale origin/main still resolves, so only the fetch says it is stale."""
        answers = [_done("", 128, "could not read from remote"), _done("a" * 40 + "\n")]
        with patch("gh_issue_handoff.subprocess.run", side_effect=answers) as run:
            sha, why = gh_issue._origin_main_sha(Path("/caller"))
        self.assertIsNone(sha)
        self.assertIn("could not read from remote", why)
        self.assertEqual(run.call_count, 1)

    def test_l1_post_runs_in_the_callers_folder(self):
        with patch("gh_issue_handoff.subprocess.run", return_value=_done("", 3)) as run:
            code = gh_issue._run_l1_post(["--repo", FORGE], Path("/caller"))
        self.assertEqual(code, 3)
        self.assertEqual(run.call_args.args[0], ["mise", "run", "l1-post", "--", "--repo", FORGE])
        self.assertEqual(run.call_args.kwargs["cwd"], Path("/caller"))


class TheHandoffFile(Filing):
    def test_a_symlinked_handoff_file_is_refused(self):
        link = self.tmp / "link.md"
        link.symlink_to(self.handoff_path)
        code, _, err = self.run_main(self.argv("--handoff-file", str(link)))
        self.assert_refused_before_creation(code, err, "must name a regular, non-symlink file")

    def test_with_no_board_the_board_fields_check_is_skipped_not_failed(self):
        self.mocks["resolve_board_for_repo"].side_effect = SystemExit("[GH] No project board mapped")
        code, _, err = self.run_main(self.argv("--dry-run"))
        self.assertEqual(code, 2, err)
        defects = [line for line in err.splitlines() if line.startswith("[GH] defect: ")]
        self.assertEqual(len(defects), 1, err)
        self.assertIn("does not resolve", defects[0])
        self.assertNotIn("did not finish", err)


class WhatIsRefused(Filing):
    def test_deferring_an_existing_issue_needs_both_trigger_and_owner(self):
        for given in ([], DEFERRAL[:2], DEFERRAL[2:], [*DEFERRAL[:3], "  "]):
            with self.subTest(given=given), patch("gh_issue._defer_existing", return_value=0) as defer:
                code, _, err = self.run_main(["--repo", FORGE, "--defer-existing", "42", *given])
                self.assert_refused_before_creation(
                    code, err, "--defer-existing requires --deferral-trigger and --deferral-owner")
                defer.assert_not_called()

    def test_a_deferral_and_an_exception_together_are_refused(self):
        code, _, err = self.run_main(self.plain(*DEFERRAL, *EXCEPTION))
        self.assert_refused_before_creation(code, err, "are two discharge routes; pass one")

    def test_an_incomplete_ui_exception_is_one_defect(self):
        code, _, err = self.run_main(
            self.plain("--dry-run", "--handoff-exception", "awaiting-ui-grant"))
        self.assertEqual(code, 2, err)
        defects = [line for line in err.splitlines() if line.startswith("[GH] defect: ")]
        self.assertEqual(len(defects), 1, err)
        self.assertIn("requires --handoff-exception-reason", defects[0])

    def test_body_and_body_file_together_are_refused(self):
        code, _, err = self.run_main(self.plain("--body", "text"))
        self.assert_refused_before_creation(code, err, "pass --body or --body-file, not both")

    def test_a_refused_body_is_not_judged_as_a_tooling_exception(self):
        """The --parked-with-handoff reason is added to a refused body too, so a
        reason that names the exception must not add a second defect."""
        rule = "the body declares Tooling Exception"
        self.mocks["fetch_milestones"].return_value = {"0.3": 1, "0.4": 3, "Later": 2}
        parked = self.plain("--dry-run", "--milestone", "0.4", "--parked-with-handoff",
                            "waits for the tooling exception ruling", drop=("--milestone",))
        with patch("gh_issue.repo_filters_milestones", return_value=True):
            _, _, read = self.run_main(parked)
            _, _, refused = self.run_main([*parked, "--body", "text"])
        self.assertIn(rule, read)
        defects = [line for line in refused.splitlines() if line.startswith("[GH] defect: ")]
        self.assertEqual(len(defects), 1, refused)
        self.assertIn("pass --body or --body-file, not both", defects[0])


class WhatIsFiled(Filing):
    def test_a_dash_body_file_reads_standard_input(self):
        with patch.object(sys, "stdin", io.StringIO("from standard input\n")):
            code, _, err = self.run_main(self.plain("--body-file", "-", drop=("--body-file",)))
        self.assertEqual(code, 0, err)
        self.assertEqual(self.mocks["create_issue"].call_args.args[2], "from standard input\n")

    def test_a_failed_creation_exits_1_and_starts_no_later_step(self):
        self.mocks["create_issue"].return_value = None
        code, _, err = self.run_main(self.plain())
        self.assertEqual(code, 1, err)
        self.assertEqual(self.owed(), [])
        self.mocks["_route_at_filing"].assert_not_called()
        self.mocks["add_to_board"].assert_not_called()


class TheOrderOfSteps(Filing):
    def test_board_fields_are_checked_before_the_prior_owner_search(self):
        code, _, err = self.run_main(self.plain(drop=("--theme",)))
        self.assert_refused_before_creation(code, err, "--theme is required")
        self.mocks["find_prior_owners"].assert_not_called()

    def test_the_board_check_then_the_account_then_the_milestone_read(self):
        """Milestones read under the wrong account answer for the wrong repo."""
        seen = self.order_of("refuse_overlay_only_board", "apply_project_identity",
                             "fetch_milestones", "find_prior_owners", "create_issue")
        code, _, err = self.run_main(self.plain())
        self.assertEqual(code, 0, err)
        self.assertEqual(seen, ["refuse_overlay_only_board", "apply_project_identity",
                                "fetch_milestones", "find_prior_owners", "create_issue"])

    def test_the_obligation_is_stored_before_the_route_is_recorded(self):
        seen = self.order_of("create_issue", "_route_at_filing", "add_to_board")
        real = gh_issue.handoff_owed.record

        def record(*args, **kwargs):
            seen.append("record")
            return real(*args, **kwargs)
        with patch("gh_issue.handoff_owed.record", side_effect=record):
            code, _, err = self.run_main(self.plain())
        self.assertEqual(code, 0, err)
        self.assertEqual(seen, ["create_issue", "record", "_route_at_filing", "add_to_board"])


class StillOwedAtExit(Filing):
    def test_handoffs_still_owed_are_printed_with_their_discharge(self):
        gh_issue.handoff_owed.record(FORGE, 42, URL)
        _, _, err = _quiet(gh_issue._print_owed)
        self.assertIn("Still owed:", err)
        self.assertIn(f"{FORGE}#42 {URL}", err)
        self.assertIn(gh_issue.handoff_owed.discharge_command(FORGE, 42, None), err)

    def test_nothing_owed_prints_nothing(self):
        _, _, err = _quiet(gh_issue._print_owed)
        self.assertEqual(err, "")


if __name__ == "__main__":
    unittest.main()
