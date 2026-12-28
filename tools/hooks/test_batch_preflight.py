#!/usr/bin/env python3
"""Tests for `batch_preflight.py` (harmonic-forge#509 AC1/AC2).

Hermetic — `gh` is patched throughout. `#500`'s tests read operator machine
state and turned CI red on `main` (fixed in #505), and `#502`'s wrote to the
operator's live authorization store. Neither happens here: nothing in this file
calls `gh`, and nothing touches the real state file.
"""
from __future__ import annotations

import io
import json
import shlex
import subprocess
import sys
import unittest
from pathlib import Path
from unittest import mock

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE))

import batch_preflight as bp  # noqa: E402


def issue(labels: list[str], state: str = "OPEN") -> str:
    return json.dumps({"state": state,
                       "labels": [{"name": n} for n in labels]})


class ShimMarkerTests(unittest.TestCase):
    """harmonic-forge#964 AC2: every gh call this module makes names itself to the shim."""

    def test_gh_runs_under_the_sanctioned_caller_marker(self) -> None:
        done = mock.Mock(returncode=0, stdout="[]\n")
        with mock.patch.object(bp.subprocess, "run", return_value=done) as run:
            bp._gh("pr", "list", "--repo", "vitalharmony/hrse")
        self.assertEqual(run.call_args.kwargs["env"]["GH_SHIM_CALLER"], "batch_preflight")


class ResolveRepoTests(unittest.TestCase):
    def test_a_known_prefix_resolves(self) -> None:
        self.assertEqual(bp.resolve_repo("H1631"), ("vitalharmony/hrse", "1631"))
        self.assertEqual(bp.resolve_repo("F509"),
                         ("vitalharmony/harmonic-forge", "509"))

    def test_case_is_ignored(self) -> None:
        self.assertEqual(bp.resolve_repo("h1631"), ("vitalharmony/hrse", "1631"))

    def test_an_unmapped_prefix_is_none(self) -> None:
        self.assertIsNone(bp.resolve_repo("Q4"))

    def test_a_malformed_key_is_none(self) -> None:
        for key in ("", "1631", "HH1631", "H", "H-1631"):
            with self.subTest(key=key):
                self.assertIsNone(bp.resolve_repo(key))


class PrecloseCheckTests(unittest.TestCase):
    """This guard is the expensive one: it fires on EACH close, so a batch of
    N tooling issues halts N times. That is what makes unattended tooling
    batches structurally impossible today."""

    def _check(self, payload: str | None) -> bp.Finding:
        with mock.patch.object(bp, "_gh", return_value=payload):
            return bp.check_preclose("F509")

    def test_armed_and_unsatisfied_is_unmet(self) -> None:
        f = self._check(issue(["tooling-exception", "bug"]))
        self.assertEqual(f.status, bp.UNMET)
        self.assertIn("WILL halt", f.detail)
        self.assertIn("--add-label preclose-inspected", f.detail)

    def test_the_label_alone_claims_nothing_about_the_receipt(self) -> None:
        f = self._check(issue(["tooling-exception", "preclose-inspected"]))
        self.assertEqual(f.status, bp.NOTE)
        self.assertIn("only against one open PR", f.detail)

    def test_not_armed_is_ok(self) -> None:
        """No `tooling-exception` label means the guard never arms."""
        f = self._check(issue(["bug"]))
        self.assertEqual(f.status, bp.OK)
        self.assertIn("does not arm", f.detail)

    def test_an_already_closed_issue_is_ok(self) -> None:
        f = self._check(issue(["tooling-exception"], state="CLOSED"))
        self.assertEqual(f.status, bp.OK)

    def test_an_unreadable_issue_is_unknown_not_ok(self) -> None:
        """Unknown must never read as clear — that is how a preflight becomes
        a check that always passes."""
        self.assertEqual(self._check(None).status, bp.UNKNOWN)

    def test_unparseable_json_is_unknown(self) -> None:
        self.assertEqual(self._check("not json").status, bp.UNKNOWN)

    def test_an_unmapped_key_is_unknown(self) -> None:
        with mock.patch.object(bp, "_gh", return_value=issue([])):
            self.assertEqual(bp.check_preclose("Q4").status, bp.UNKNOWN)

    def test_it_mirrors_the_guard_rather_than_being_stricter(self) -> None:
        """The guard checks label presence only, not whether a lane actually
        reviewed anything. A preflight stricter than the guard would report
        halts that will not happen."""
        source = (HERE / "block_missing_preclose_inspection.py").read_text(
            encoding="utf-8")
        self.assertIn("preclose-inspected", source)
        self.assertIn("tooling-exception", source)


class AuthorizationCheckTests(unittest.TestCase):
    def test_a_live_key_is_ok(self) -> None:
        with mock.patch("batch_context.live_batch_keys", return_value=["F509"]):
            self.assertEqual(bp.check_authorization("F509").status, bp.OK)

    def test_a_missing_key_is_unmet_and_says_how_to_fix_it(self) -> None:
        with mock.patch("batch_context.live_batch_keys", return_value=[]):
            f = bp.check_authorization("H1631")
        self.assertEqual(f.status, bp.UNMET)
        self.assertIn("BATCH H1631", f.detail)

    def test_case_is_ignored(self) -> None:
        with mock.patch("batch_context.live_batch_keys", return_value=["f509"]):
            self.assertEqual(bp.check_authorization("F509").status, bp.OK)

    def test_an_unreadable_state_is_unknown(self) -> None:
        with mock.patch("batch_context.live_batch_keys",
                        side_effect=RuntimeError):
            self.assertEqual(bp.check_authorization("F509").status, bp.UNKNOWN)


class GrantRecordTests(unittest.TestCase):
    """harmonic-forge#2242: is the live grant on GitHub, where `merge-record` reads it?"""

    def rows(self, posted, prs=()) -> list[bp.Finding]:
        import merge_grant
        with mock.patch.object(merge_grant, "is_posted", side_effect=[posted]) as asked, \
                mock.patch.object(bp, "_open_prs", return_value=list(prs)), \
                mock.patch.object(bp, "check_preclose", return_value=bp.Finding("F509", "preclose", bp.OK, "")), \
                mock.patch.object(bp, "check_release", side_effect=lambda *a: a[3]), \
                mock.patch.object(bp, "check_pr", return_value=([], None, [])), \
                mock.patch("batch_context.live_batch_keys", return_value=["F509"]):
            found, _line = bp.check_key("F509")
        asked.assert_called_once_with("F509", prs[0] if prs else None)
        return [f for f in found if f.guard == "grant on GitHub"]

    def test_the_row_says_whether_it_is_posted_and_how_to_post_it(self) -> None:
        for prs in ((), ("77",)):
            with self.subTest(prs):
                self.assertEqual([f.status for f in self.rows(True, prs)], [bp.OK])
                row, = self.rows(False, prs)
                self.assertEqual(row.status, bp.UNMET)
                self.assertIn("merge_grant.py sync", row.detail)

    def test_no_live_grant_has_no_row(self) -> None:
        self.assertEqual(self.rows(None), [])

    def test_a_grant_that_cannot_be_read_is_unknown(self) -> None:
        self.assertEqual([f.status for f in self.rows(OSError("x"))], [bp.UNKNOWN])


class ReportTests(unittest.TestCase):
    def _report(self, preclose: bp.Finding, live: list[str]) -> tuple[str, int]:
        with mock.patch.object(bp, "check_preclose", return_value=preclose), \
                mock.patch.object(bp, "_open_prs", return_value=[]), \
                mock.patch("batch_context.live_batch_keys", return_value=live):
            return bp.report(["F509"])

    def test_all_clear_exits_zero(self) -> None:
        text, code = self._report(bp.Finding("F509", "preclose", bp.OK, "fine"),
                                  ["F509"])
        self.assertEqual(code, 0)
        self.assertIn("Nothing checked above is unmet", text)

    def test_an_unmet_row_exits_one(self) -> None:
        text, code = self._report(
            bp.Finding("F509", "preclose", bp.UNMET, "will halt"), ["F509"])
        self.assertEqual(code, 1)
        self.assertIn("WILL halt", text)

    def test_unknown_alone_exits_zero_but_says_it_is_unverified(self) -> None:
        """Unknown is not a finding, and must not read as a clean bill."""
        text, code = self._report(
            bp.Finding("F509", "preclose", bp.UNKNOWN, "could not read"), ["F509"])
        self.assertEqual(code, 0)
        self.assertIn("unverified", text)

    def test_the_report_names_the_guards_it_cannot_pre_satisfy(self) -> None:
        """Silence about them would read as 'nothing else can stop you'."""
        text, _ = self._report(bp.Finding("F509", "preclose", bp.OK, "fine"),
                               ["F509"])
        for name, _why in bp.COMPOSITION_GUARDS:
            self.assertIn(name, text)

    def test_it_does_not_auto_satisfy_preclose(self) -> None:
        """AC1 is explicit: it REPORTS, it does not run preclose and tick the
        box — that would forge a review.

        Asserted on `_gh`'s actual calls, not on source text. The first version
        greped a region that structurally could not contain the string, and
        greped a second literal with exact spacing: an auto-satisfy call written
        as `_gh("issue","edit", ...)` passed all 45 tests while the preflight
        forged the review AC1 forbids.
        """
        calls: list[tuple] = []

        def record(*args: str, **_kw) -> str | None:
            calls.append(args)
            return "[]" if args[0] == "pr" else issue(["tooling-exception"])

        with mock.patch.object(bp, "_gh", side_effect=record):
            bp.report(["F509"])

        self.assertTrue(calls, "the preflight made no gh call at all")
        for call in calls:
            self.assertNotIn("edit", call, f"mutating gh call: {call}")
            self.assertNotIn("--add-label", call, f"mutating gh call: {call}")
            self.assertIn(call[:2], (("issue", "view"), ("pr", "list")),
                          f"non-read gh verb: {call}")

    def test_every_gh_call_the_preflight_makes_is_a_read(self) -> None:
        """The general form of the above: no mutating verb, ever, for any key."""
        calls: list[tuple] = []
        with mock.patch.object(bp, "_gh",
                               side_effect=lambda *a, **kw: (calls.append(a),
                                                       issue([]))[1]):
            bp.report(["F509", "H1631"])
        mutating = {"edit", "create", "close", "comment", "delete", "merge"}
        for call in calls:
            self.assertFalse(mutating & set(call), f"mutating gh call: {call}")


class ExitCodeTests(unittest.TestCase):
    """0 green, 1 a finding, 2 could not run — a tool returning non-zero for
    both leaves a caller unable to tell a finding from misconfiguration."""

    def _main(self, argv: list[str], **patches) -> int:
        with mock.patch.object(sys, "stdout", io.StringIO()), \
                mock.patch.object(sys, "stderr", io.StringIO()):
            for target, kw in patches.items():
                mock.patch.object(bp, target, **kw).start()
            try:
                return bp.main(argv)
            finally:
                mock.patch.stopall()

    def test_no_keys_exits_two(self) -> None:
        self.assertEqual(self._main([]), 2)

    def test_from_state_with_an_unreadable_store_exits_two(self) -> None:
        with mock.patch("batch_context.live_batch_keys", side_effect=RuntimeError), \
                mock.patch.object(sys, "stdout", io.StringIO()), \
                mock.patch.object(sys, "stderr", io.StringIO()):
            self.assertEqual(bp.main(["--from-state"]), 2)

    def test_a_finding_exits_one(self) -> None:
        code = self._main(["--key", "F509"],
                          report={"return_value": ("x", 1)})
        self.assertEqual(code, 1)


FORGE = "vitalharmony/harmonic-forge"
HEAD = "a" * 40
MERGE_LINE = f"gh pr merge 77 --repo {FORGE} --squash --match-head-commit {HEAD}"


class PullRequestTests(unittest.TestCase):
    """harmonic-forge#2134. The guards' own decision functions run for real;
    only their reads are replaced."""

    def setUp(self) -> None:
        import batch_auth
        import block_undetermined_phase_close as phase
        self.guard, self.phase, self.auth = bp._merge_hook, phase, batch_auth
        self.view = {"state": "OPEN", "isDraft": False, "mergeable": "MERGEABLE", "headRefOid": HEAD}
        self.labels = {"tooling-exception", "preclose-inspected"}
        self.issues: list[str] | str = ["2134"]
        self.receipt, self.ci = True, ("green", "verify:success", HEAD)
        self.phase_reason = None
        def receipt(repo, issue, head, pr, **_kw):
            self.assertEqual((repo, issue, head, pr), (FORGE, "2134", HEAD, "77"))
            return self.receipt

        def gh(*args, **_kw):
            """Answers the one PR read. Any other call, a write included, fails."""
            self.assertEqual(args, ("pr", "view", "77", "--repo", FORGE, "--json",
                                    "state,isDraft,mergeable,headRefOid"))
            return self.view and json.dumps(self.view)

        self.receipts = mock.Mock(side_effect=receipt)
        for target, name, value in (
                (bp, "_gh", gh),
                (self.guard, "merge_issues", lambda *a: self.issues),
                (self.guard, "labels_for", lambda *a: self.labels),
                (self.guard, "_pr_head_sha", lambda *a, **k: HEAD),
                (self.guard, "_preclose_receipt_ok", self.receipts),
                (self.guard, "_stale_receipt_message", lambda *a, **k: "no receipt covers this head"),
                (phase, "issues_closed_by_pr", lambda *a: {"2134"}),
                (phase, "_decide", lambda *a: self.phase_reason),
                (batch_auth, "STATE_PATH", Path("/nonexistent/batch.json")),  # never the operator's own approvals
                (batch_auth, "merge_ci_state", lambda *a, **k: self.ci)):
            patch = mock.patch.object(target, name, value)
            patch.start()
            self.addCleanup(patch.stop)

    def rows(self) -> tuple[dict[str, str], str | None]:
        found, line, _issues = bp.check_pr("F2134", FORGE, "77")
        return {f.guard: f.status for f in found}, line

    def test_everything_met_prints_a_line_both_guards_allow(self) -> None:
        rows, line = self.rows()
        self.assertEqual(set(rows.values()), {bp.OK}, rows)
        self.assertEqual(line, MERGE_LINE)
        tokens = shlex.split(line)
        self.assertIsNone(self.guard.decide_targets(
            [(FORGE, "77", "pr", False)], None,
            lambda n: self.guard.merge_head_commits(line, n), strict_repo=True))
        self.assertIsNone(self.phase.segment_verdict(tokens, None, {}, strict_repo=True))

    def test_a_missing_label_does_not_hide_a_missing_receipt(self) -> None:
        self.labels, self.receipt = {"tooling-exception"}, False
        rows, line = self.rows()
        self.assertEqual((rows["preclose guard"], rows["review receipt"]), (bp.UNMET, bp.UNMET))
        self.assertIsNone(line)

    def test_a_missing_label_with_a_valid_receipt_shows_the_receipt_ok(self) -> None:
        self.labels = {"tooling-exception"}
        rows, line = self.rows()
        self.assertEqual((rows["preclose guard"], rows["review receipt"]), (bp.UNMET, bp.OK))
        self.assertIsNone(line)

    def test_a_pr_that_is_not_open_gets_one_note_and_no_line(self) -> None:
        for state in ("MERGED", "CLOSED"):
            with self.subTest(state):
                self.view["state"] = state
                self.assertEqual(self.rows(), ({"pull request": bp.NOTE}, None))

    def test_a_draft_that_conflicts_shows_both(self) -> None:
        self.view.update(isDraft=True, mergeable="CONFLICTING")
        rows, line = self.rows()
        self.assertEqual((rows["draft"], rows["pull request"]), (bp.UNMET, bp.UNMET))
        self.assertIsNone(line)

    def test_a_guard_checking_another_issue_prints_no_line(self) -> None:
        """A `feat/99-x` branch whose title names this issue: the guard checks #99."""
        with mock.patch.object(bp, "_open_prs", return_value=["77"]), \
                mock.patch.object(bp, "check_pr", return_value=(
                    [bp.Finding("F2134", "CI", bp.OK, "x")], MERGE_LINE, ["99"])), \
                mock.patch("batch_context.live_batch_keys", return_value=[]):
            found, line = bp.check_key("F2134")
        self.assertEqual({f.guard: f.status for f in found}["guarded issue"], bp.UNKNOWN)
        self.assertIsNone(line)

    def test_a_failed_label_read_is_an_unknown_receipt(self) -> None:
        """The guard refused for the label; the second read then fails."""
        self.labels = {"tooling-exception"}
        reads = mock.Mock(side_effect=[self.labels, RuntimeError("HTTP 502")])
        with mock.patch.object(self.guard, "labels_for", reads):
            rows, line = self.rows()
        self.assertEqual((rows["preclose guard"], rows["review receipt"]), (bp.UNMET, bp.UNKNOWN))
        self.assertIsNone(line)

    def test_an_ordinary_issue_is_not_asked_for_a_receipt(self) -> None:
        self.labels = {"bug"}
        self.assertNotIn("review receipt", self.rows()[0])
        self.receipts.assert_not_called()

    def test_the_receipt_is_asked_for_once(self) -> None:
        self.rows()
        self.assertEqual(self.receipts.call_count, 1)

    def test_a_receipt_that_does_not_cover_the_head_is_unmet(self) -> None:
        """The harmonic-forge#2055 case: labeled, but the reviewed commit is not on GitHub."""
        self.receipt = False
        rows, line = self.rows()
        self.assertEqual(rows["preclose guard"], bp.UNMET)
        self.assertIsNone(line)

    def test_the_phase_guard_is_asked(self) -> None:
        self.phase_reason = "no shipped evidence"
        rows, line = self.rows()
        self.assertEqual(rows["phase guard"], bp.UNMET)
        self.assertIsNone(line)

    def test_a_pr_that_names_no_issue_is_unmet(self) -> None:
        self.issues = self.guard.UNRESOLVED
        rows, line = self.rows()
        self.assertEqual(rows["preclose guard"], bp.UNMET)
        self.assertIsNone(line)

    def test_draft_and_conflicts_are_unmet(self) -> None:
        for change, row in (({"isDraft": True}, "draft"), ({"mergeable": "CONFLICTING"}, "pull request")):
            with self.subTest(change), mock.patch.dict(self.view, change):
                rows, line = self.rows()
                self.assertEqual(rows[row], bp.UNMET)
                self.assertIsNone(line)

    def test_unfinished_ci_is_not_yet_and_red_ci_is_unmet(self) -> None:
        for state, status in (("pending", bp.NOT_YET), ("absent", bp.NOT_YET), ("red", bp.UNMET),
                              ("unknown", bp.UNKNOWN), ("something new", bp.UNKNOWN)):
            with self.subTest(state):
                self.ci = (state, "x", HEAD)
                rows, line = self.rows()
                self.assertEqual(rows["CI"], status)
                self.assertIsNone(line)

    def test_ci_for_another_head_is_not_this_heads_ci(self) -> None:
        self.ci = ("green", "x", "b" * 40)
        self.assertEqual(self.rows()[0]["CI"], bp.UNKNOWN)

    def test_unknown_mergeability_is_not_yet(self) -> None:
        self.view["mergeable"] = "UNKNOWN"
        rows, line = self.rows()
        self.assertEqual(rows["pull request"], bp.NOT_YET)
        self.assertIsNone(line)

    def test_an_unreadable_pr_is_unknown(self) -> None:
        self.view = None
        self.assertEqual(self.rows(), ({"pull request": bp.UNKNOWN}, None))

    def report(self, prs: list[str] | None, live: tuple[str, ...] = ()) -> tuple[str, int]:
        with mock.patch.object(bp, "_open_prs", return_value=prs), \
                mock.patch.object(bp, "check_preclose",
                                  return_value=bp.Finding("F2134", "preclose", bp.OK, "x")), \
                mock.patch("batch_context.live_batch_keys", return_value=list(live)):
            return bp.report(["F2134"])

    def test_the_report_prints_the_line_and_what_it_did_not_check(self) -> None:
        """No BATCH is a note, not a halt: `close` also permits a merge."""
        text, code = self.report(["77"])
        self.assertEqual(code, 0)
        self.assertIn(MERGE_LINE, text)
        self.assertIn(bp.NOT_CHECKED, text)
        self.assertNotIn("WILL halt", text)

    def test_neither_batch_state_reads_as_covering_the_merge(self) -> None:
        for live, says in (((), "no live BATCH"), (("F2134",), "is not checked")):
            with self.subTest(live):
                text, _code = self.report(["77"], live)
                row = next(l for l in text.splitlines() if "batch authorization" in l)
                self.assertTrue(row.startswith("[ note ]") and says in row, row)
                self.assertIn("a free merge slot on the BATCH grant", text)
                self.assertNotIn("Nothing known will halt", text)

    def test_the_report_asks_the_release_approval(self) -> None:
        """harmonic-forge#2150: through the report itself, not only the helper."""
        import release_grant as rg
        for state, says in ((rg.COVERED, "covered by the operator's `/release 0.5`"), (rg.NONE, rg.NOT_COVERED_PHRASE)):
            with self.subTest(state), mock.patch.object(
                    rg, "report_row", return_value=rg.Outcome(state, "", "0.5")) as asked:
                text, _code = self.report(["77"])
                self.assertIn(says, next(l for l in text.splitlines() if "batch authorization" in l))
                self.assertEqual(asked.call_args.args[:2], (FORGE, "77"))

    def test_without_one_open_pr_the_release_approval_is_not_checked(self) -> None:
        """harmonic-forge#2150: a failed list, or two PRs, never reads as "nothing is approved"."""
        import release_grant as rg
        for prs, says in ((None, "could not be checked"), (["77", "78"], "could not be checked"),
                          ([], "no live authorization")):
            with self.subTest(prs):
                text, _code = self.report(prs)
                self.assertIn(says, next(l for l in text.splitlines() if "batch authorization" in l))
                self.assertNotIn(rg.NOT_COVERED_PHRASE, text)

    def test_the_report_has_no_line_and_exits_one_while_ci_runs(self) -> None:
        self.ci = ("pending", "x", HEAD)
        text, code = self.report(["77"])
        self.assertEqual(code, 1)
        self.assertNotIn("gh pr merge 77", text)
        self.assertIn("Not ready yet", text)
        self.assertNotIn("WILL halt", text)

    def test_two_prs_or_an_unreadable_list_is_unknown(self) -> None:
        for prs in (["77", "78"], None):
            with self.subTest(prs):
                text, _code = self.report(prs, live=("F2134",))
                self.assertIn("unverified", text)
                self.assertNotIn("Merge line", text)


class FailedReadTests(unittest.TestCase):
    """harmonic-forge#2134 AC 4: the guards read a failed GitHub call as clear
    unless they run in strict mode, so the failure is made at the subprocess."""

    def test_a_failed_read_inside_a_guard_is_unknown(self) -> None:
        failed = mock.Mock(returncode=1, stdout="", stderr="HTTP 502")
        import block_undetermined_phase_close as phase
        with mock.patch.object(bp._merge_hook, "_run_gh", return_value=failed), \
                mock.patch.object(phase, "_run_gh", return_value=failed):
            found, issues = bp.check_merge_guards("F2134", FORGE, "77", HEAD)
        self.assertEqual({f.guard: f.status for f in found},
                         {"preclose guard": bp.UNKNOWN, "phase guard": bp.UNKNOWN})
        self.assertEqual(issues, [])


class OpenPrTests(unittest.TestCase):
    def test_branch_or_title_names_the_issue(self) -> None:
        prs = [{"number": 1, "headRefName": "feat/2134-x", "title": "t"},
               {"number": 2, "headRefName": "odd", "title": "t (harmonic-forge#2134)"},
               {"number": 3, "headRefName": "feat/21345-x", "title": "t (hrse#2134)"}]
        with mock.patch.object(bp, "_gh", return_value=json.dumps(prs)):
            self.assertEqual(bp._open_prs(FORGE, "2134"), ["1", "2"])

    def listed(self, *prs: tuple[int, str, str]) -> list[str] | None:
        rows = [{"number": n, "headRefName": b, "title": t} for n, b, t in prs]
        with mock.patch.object(bp, "_gh", return_value=json.dumps(rows)):
            return bp._open_prs(FORGE, "2134")

    def test_a_name_the_guard_refuses_is_still_found(self) -> None:
        self.assertEqual(self.listed((4, "l1/f2134-x", "t (harmonic-forge#2134 AC1)")), ["4"])

    def test_a_pr_that_also_names_another_issue_is_found(self) -> None:
        self.assertEqual(self.listed((5, "l1/f2134-x", "t (harmonic-forge#99)"),
                                     (6, "l1/h2134-x", "t"), (7, "odd", "after #2134")), ["5"])

    def test_the_list_is_read_to_its_cap(self) -> None:
        """The stub returns only as many rows as were asked for."""
        rows = [{"number": n, "headRefName": "odd", "title": "t"} for n in range(bp.PR_LIMIT + 1)]

        def gh(*args, **_kw):
            return json.dumps(rows[:int(args[args.index("--limit") + 1])])

        with mock.patch.object(bp, "_gh", gh):
            self.assertIsNone(bp._open_prs(FORGE, "2134"))
        self.assertGreaterEqual(bp.PR_LIMIT, 200)

    def test_an_unreadable_or_full_list_is_none(self) -> None:
        with mock.patch.object(bp, "_gh", return_value=None):
            self.assertIsNone(bp._open_prs(FORGE, "2134"))
        self.assertIsNone(self.listed(*((n, "odd", "t") for n in range(bp.PR_LIMIT))))

    def test_an_unreadable_list_has_no_row_that_vouches_for_the_receipt(self) -> None:
        both = issue(["tooling-exception", "preclose-inspected"])
        with mock.patch.object(bp, "_gh", lambda *a, **k: both if a[0] == "issue" else None), \
                mock.patch("batch_context.live_batch_keys", return_value=[]):
            found, line = bp.check_key("F2134")
        self.assertEqual({f.guard: f.status for f in found}["pull request"], bp.UNKNOWN)
        self.assertNotIn(bp.OK, [f.status for f in found])
        self.assertIsNone(line)


class AfterBashTests(unittest.TestCase):
    CREATE = "gh pr create --repo vitalharmony/hrse --title 't (hrse#3090)' --body-file /x.md"
    URL = "https://github.com/vitalharmony/hrse/pull/3095\n"

    def run_hook(self, command: str = CREATE, stdout: str = URL, lane: str | None = "1",
                 check=None) -> tuple[str, mock.Mock]:
        check = check or mock.Mock(return_value=(
            [bp.Finding("PR 3095", "CI", bp.NOT_YET, "pending")], None, ["3090"]))
        payload = json.dumps({"tool_name": "Bash", "tool_input": {"command": command},
                              "tool_response": {"stdout": stdout, "stderr": ""}})
        out = io.StringIO()
        with mock.patch.object(bp, "check_pr", check), mock.patch.object(sys, "stdout", out), \
                mock.patch.object(sys, "stdin", io.StringIO(payload)), \
                mock.patch.dict(bp.os.environ, {"LANE": lane or ""}):
            self.assertEqual(bp._after_bash_main(), 0)
        return out.getvalue(), check

    def test_lane_1_sees_the_report_for_the_pr_it_opened(self) -> None:
        out, check = self.run_hook()
        check.assert_called_once_with("PR 3095", "vitalharmony/hrse", "3095")
        text = json.loads(out)["hookSpecificOutput"]["additionalContext"]
        self.assertIn("not yet", text)
        self.assertIn(f"{bp.RERUN}H3090", text)
        self.assertTrue(Path(bp.RERUN.split()[1]).is_absolute())

    def test_other_lanes_and_no_lane_see_nothing(self) -> None:
        for lane in ("2", "3", None):
            with self.subTest(lane):
                out, check = self.run_hook(lane=lane)
                self.assertEqual(out, "")
                check.assert_not_called()

    def test_other_commands_and_a_failed_create_see_nothing(self) -> None:
        for command, stdout in (("gh pr view 3095", self.URL), (self.CREATE, "a pull request failed"),
                                ("echo gh pr create", self.URL),
                                ('n="$(grep -c "don\'t" README.md)"; echo "$n"', "0")):
            with self.subTest(command):
                self.assertEqual(self.run_hook(command, stdout)[0], "")

    def test_every_printed_pr_is_reported_and_a_comment_link_is_not(self) -> None:
        other = "https://github.com/vitalharmony/hrse/pull/2100"
        for extra, prs in ((f"{other}#issuecomment-1\n", ["3095"]), (f"{other}\n", ["3095", "2100"])):
            with self.subTest(extra):
                out, check = self.run_hook(self.CREATE + " && gh pr edit 2100", self.URL + extra)
                self.assertEqual([c.args[2] for c in check.call_args_list], prs)
                self.assertNotIn("just opened", out)

    def test_a_failure_says_so_and_still_exits_zero(self) -> None:
        out, _ = self.run_hook(check=mock.Mock(side_effect=RuntimeError("boom")))
        self.assertIn("did not finish", json.loads(out)["hookSpecificOutput"]["additionalContext"])

    def test_the_stored_command_form_reaches_the_hook_and_no_payload_is_a_usage_error(self) -> None:
        script = [sys.executable, str(HERE / "batch_preflight.py")]
        env = {**bp.os.environ, "LANE": "1"}
        for payload, code, text in (("not json", 0, ""), ("", 2, "no keys")):
            with self.subTest(payload):
                done = subprocess.run(script, input=payload, capture_output=True, text=True,
                                      timeout=30, env=env)
                self.assertEqual(done.returncode, code)
                self.assertIn(text, done.stdout + done.stderr)
                self.assertEqual(done.stdout, "")

    def test_a_slow_read_ends_with_the_same_message(self) -> None:
        """A real process: the watchdog ends it with os._exit."""
        code = ("import sys, time; sys.path.insert(0, sys.argv[1]); import batch_preflight as bp\n"
                "bp.REPORT_SECONDS = 0.2; bp._printed_prs = lambda raw: [('r', '1')]\n"
                "bp._pr_report = lambda prs: time.sleep(5)\n"
                "sys.exit(bp._after_bash_main())")
        done = subprocess.run([sys.executable, "-c", code, str(HERE)], input="{}",
                              capture_output=True, text=True, timeout=30)
        self.assertEqual(done.returncode, 0, done.stderr)
        self.assertIn("did not finish", done.stdout)


if __name__ == "__main__":
    unittest.main()
