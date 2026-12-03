#!/usr/bin/env python3
"""harmonic-forge#1694 AC2: `l1_post.py --kind retest --gate-result <id>`
records the operator's Retest ruling (R-0222).

It refuses unless the named comment is this issue's newest Lane 3 gate report
(belt classifier: footer `kind=gate-result` + `posted-by=LANE3`), with an
intact `body-sha256`, verdict FAIL or BLOCKED, naming the SHA `--sha` names.
The `Ruling` lead begins with `Retest`. The footer carries `kind=retest;
sha=<gated sha>; gate-result=<id>;`. Every GitHub read is stubbed.
Run: `python3 -m unittest tools/gh/test_l1_post_retest.py`."""
import hashlib
import importlib.util
import os
import subprocess
import sys
import unittest
import unittest.mock as mock
from pathlib import Path

ROOT = Path(__file__).resolve().parent
sys.path.insert(0, str(ROOT))
sys.path.insert(0, str(ROOT.parent / "lane"))


def load(name: str):
    spec = importlib.util.spec_from_file_location(name, ROOT / f"{name}.py")
    module = importlib.util.module_from_spec(spec)
    assert spec and spec.loader
    spec.loader.exec_module(module)
    return module


l1_post = load("l1_post")
import _retest  # noqa: E402
import lane1_rebase  # noqa: E402
import watch_lane_posts as watch  # noqa: E402

SCRIPT = ROOT / "l1_post.py"
CHILD_ENV = {**os.environ, "HARMONIC_FORGE_TESTING": "1"}
SHA = "c" * 40
OTHER = "d" * 40


AT = "2026-11-30T00:00:00Z"


def gate(comment_id, verdict, sha=SHA, *, poster="LANE3", digest=True, edited=False,
         github_edited=False):
    head_sha = f"Head-SHA: `{sha}`\n" if sha else ""
    prefix = (f"## Lane 3 Gate Results — {verdict}\n\n**Verdict:** {verdict}\n"
              f"{head_sha}CI: green\n\nTCs ran.")
    field = f" body-sha256={hashlib.sha256(prefix.encode()).hexdigest()};" if digest else ""
    body = f"{prefix}\n\n<!-- l1-post v1; kind=gate-result; posted-by={poster};{field} -->\n"
    if edited:
        body = body.replace("TCs ran.", "TCs ran twice.")
    # GitHub's own edit record (harmonic-forge#1694 mechanism B).
    updated = "2026-11-30T01:00:00Z" if github_edited else AT
    return {"id": comment_id, "body": body, "created_at": AT, "updated_at": updated}


def discussion_gate(comment_id, verdict, sha=SHA, *, poster="LANE3"):
    """A gate report posted with `mise run lane-comment`'s default footer,
    `kind=discussion; posted-by=<poster>`, no digest (harmonic-forge#1694 D147)."""
    body = (f"## Lane 3 Gate Results — {verdict}\n\n**Verdict:** {verdict}\n"
            f"Head-SHA: `{sha}`\nCI: green\n\nTCs ran.\n\n"
            f"<!-- l1-post v1; kind=discussion; posted-by={poster} -->\n")
    return {"id": comment_id, "body": body, "created_at": AT, "updated_at": AT}


RETEST_BODY = ("## Retest: F7 -- TC3's expectation was wrong\n\n"
               "**Finding:** TC3 asserted the old wording; the code is right.\n"
               "**Ruling:** Retest (operator, R-0222)\n"
               "**Next:** Lane 3 re-specs TC3 and re-gates.\n\n### Evidence\nlong\n")


class ValidateTests(unittest.TestCase):
    """`_retest.validate`: the live checks on the named gate report."""

    def refusals(self, comments, gate_id=10, sha=SHA):
        return _retest.validate(comments, gate_id, sha)

    def test_the_newest_lane3_fail_on_the_sha_is_accepted(self):
        self.assertEqual(self.refusals([gate(5, "PASS"), gate(10, "FAIL")]), [])

    def test_a_blocked_report_is_accepted(self):
        self.assertEqual(self.refusals([gate(10, "BLOCKED")]), [])

    def test_a_pass_is_refused_naming_the_verdict(self):
        """Kill check 11: accepting a PASS."""
        found = self.refusals([gate(10, "PASS")])
        self.assertTrue(any("verdict is PASS" in r for r in found), found)

    def test_a_report_that_is_not_the_newest_is_refused(self):
        """Kill check 11: accepting a report that is not the newest."""
        found = self.refusals([gate(10, "FAIL"), gate(12, "FAIL")])
        self.assertTrue(any("not the issue's newest" in r and "12" in r for r in found), found)

    def test_a_newer_possible_report_of_any_poster_supersedes(self):
        """F1694 reforge (D146): the newest-report check is a block, so it
        reads `may_be`. A newer report stamped `LANE-unset` may be a gate
        report, so a retest naming the older one is refused. Reading the
        strict classifier there accepts it."""
        found = self.refusals([gate(10, "FAIL"), gate(12, "FAIL", poster="LANE-unset")])
        self.assertTrue(any("not the issue's newest" in r and "12" in r for r in found), found)

    def test_a_newer_discussion_footer_fail_supersedes(self):
        """Pitch change 3: a retest naming an older FAIL while a newer
        discussion-footer FAIL stands is refused."""
        found = self.refusals([gate(10, "FAIL"), discussion_gate(12, "FAIL")])
        self.assertTrue(any("not the issue's newest" in r and "12" in r for r in found), found)

    def test_a_report_not_posted_by_lane3_is_refused(self):
        found = self.refusals([gate(10, "FAIL", poster="LANE1")])
        self.assertTrue(any("not an unedited Lane 3 gate report" in r for r in found), found)

    def test_a_report_without_a_digest_is_accepted(self):
        """D147: a digest is not grant evidence (the author computes it);
        absence is not a mismatch."""
        self.assertEqual(self.refusals([gate(10, "FAIL", digest=False)]), [])

    def test_a_discussion_footer_lane3_report_is_accepted(self):
        """D147: the shape `mise run lane-comment` writes by default (74 of 98
        real gate reports). Dropping the widening refuses it."""
        self.assertEqual(self.refusals([discussion_gate(10, "FAIL")]), [])

    def test_a_discussion_footer_report_not_by_lane3_is_refused(self):
        found = self.refusals([discussion_gate(10, "FAIL", poster="LANE2")])
        self.assertTrue(any("not an unedited Lane 3 gate report" in r for r in found), found)

    def test_an_edited_report_is_refused(self):
        """Pass-2 finding J: text appended after a valid footer. The footer is
        still the comment's own (so `grants` passes), and only the digest
        check rejects it. Disabling that branch leaves no refusal."""
        report = gate(10, "FAIL")
        report["body"] += "Appended after posting.\n"
        found = self.refusals([report])
        self.assertEqual(found, ["comment 10 was edited after it was posted (body-sha256 mismatch)"])

    def test_a_report_github_shows_edited_is_refused(self):
        """Pitch-inspection item 1 (R-0419): the producer refuses what
        `lane1_rebase` would never admit -- a report whose footer and digest
        are intact but whose `updated_at` is after its `created_at`, or whose
        timestamps are unreadable. Dropping the check accepts both."""
        found = self.refusals([gate(10, "FAIL", github_edited=True)])
        self.assertTrue(any("10 is not shown unedited by GitHub" in r for r in found), found)
        report = gate(10, "FAIL")
        del report["updated_at"]
        found = self.refusals([report])
        self.assertTrue(any("10 is not shown unedited by GitHub" in r for r in found), found)

    def test_a_comment_not_on_the_issue_is_refused(self):
        found = self.refusals([gate(11, "FAIL")])
        self.assertIn("not a comment on this issue", found[0])

    def test_a_report_on_another_sha_is_refused(self):
        found = self.refusals([gate(10, "FAIL", OTHER)])
        self.assertTrue(any("not --sha" in r for r in found), found)

    def test_a_report_naming_no_sha_is_refused(self):
        found = self.refusals([gate(10, "FAIL", None)])
        self.assertTrue(any("names no gated SHA" in r for r in found), found)

    def test_an_abbreviated_gated_sha_matches(self):
        self.assertEqual(self.refusals([gate(10, "FAIL", SHA[:8])]), [])

    def test_unreadable_comments_refuse(self):
        self.assertTrue(self.refusals(None))

    def test_a_report_already_ruled_by_an_intact_retest_is_refused(self):
        """Epoch-1 sticky-wicket PATCH, survivor D (amended AC2): a second
        retest naming a report an intact, granting retest already ruled is
        refused. Dropping the `earlier` check accepts it."""
        prefix = "## Retest\n\n**Finding:** TC3\n**Ruling:** Retest\n**Next:** re-test"
        digest = hashlib.sha256(prefix.encode()).hexdigest()
        ruled = {"id": 11, "created_at": AT, "updated_at": AT,
                 "body": (f"{prefix}\n\n<!-- l1-post v1; kind=retest; sha={SHA}; "
                          f"gate-result=10; body-sha256={digest}; -->")}
        found = self.refusals([gate(10, "FAIL"), ruled])
        self.assertIn("comment 10 is already ruled by retest 11", found)

    def test_a_digestless_earlier_retest_does_not_count_as_a_ruling(self):
        """The `_intact` half of the check: a retest that carries no
        body-sha256 still grants (D147: a digest is not grant evidence) but
        `lane1_rebase` never lets it clear a report, so it has ruled nothing
        and a fresh one is accepted. Stubbing `_intact` to True refuses it."""
        prefix = "## Retest\n\n**Finding:** TC3\n**Ruling:** Retest\n**Next:** re-test"
        bare = {"id": 11, "created_at": AT, "updated_at": AT,
                "body": (f"{prefix}\n\n<!-- l1-post v1; kind=retest; sha={SHA}; "
                         f"gate-result=10; -->")}
        self.assertTrue(watch.grants(bare, "l1", "retest"))
        found = self.refusals([gate(10, "FAIL"), bare])
        self.assertFalse(any("already ruled" in r for r in found), found)


class RulingLeadTests(unittest.TestCase):
    def test_retest_is_a_kind_with_its_lead_fields(self):
        self.assertEqual(l1_post.LEAD_FIELDS["retest"], ("Finding", "Ruling", "Next"))

    def test_a_ruling_beginning_with_retest_is_accepted(self):
        l1_post.validate_retest_ruling(RETEST_BODY)
        l1_post.validate_lead("retest", RETEST_BODY)

    def test_a_reimplement_ruling_is_refused(self):
        """Kill check 11: dropping the `Ruling: Retest` check."""
        with self.assertRaises(SystemExit) as caught:
            l1_post.validate_retest_ruling(RETEST_BODY.replace("Retest (operator", "Reimplement (operator"))
        self.assertIn("must begin with `Retest`", str(caught.exception.code))

    def test_a_word_merely_starting_with_retest_is_refused(self):
        with self.assertRaises(SystemExit):
            l1_post.validate_retest_ruling(RETEST_BODY.replace("Retest (operator", "Retested (operator"))

    def test_a_missing_ruling_is_refused(self):
        with self.assertRaises(SystemExit):
            l1_post.validate_retest_ruling(RETEST_BODY.replace("**Ruling:** Retest (operator, R-0222)\n", ""))


class ArgumentShapeTests(unittest.TestCase):
    """Before any git or GitHub read, as `--kind carry-forward`'s."""

    def run_l1(self, extra, lane):
        env = {k: v for k, v in CHILD_ENV.items() if k != "LANE"}
        if lane is not None:
            env["LANE"] = lane
        return subprocess.run([sys.executable, str(SCRIPT), "--issue", "1", "--sha", "HEAD",
                               "--branch", "feat/1-x", "--file", "/nonexistent", *extra],
                              capture_output=True, text=True, env=env)

    RT = ["--kind", "retest", "--gate-result", "10"]

    def test_retest_is_an_accepted_kind(self):
        self.assertNotIn("invalid choice", self.run_l1(self.RT, "1").stderr)

    def test_lane_2_is_refused(self):
        result = self.run_l1(self.RT, "2")
        self.assertNotEqual(result.returncode, 0)
        self.assertIn("--kind retest is Lane 1's alone; LANE is '2'", result.stderr)

    def test_lane_unset_is_refused(self):
        result = self.run_l1(self.RT, None)
        self.assertNotEqual(result.returncode, 0)
        self.assertIn("LANE is None", result.stderr)

    def test_gate_result_is_required(self):
        result = self.run_l1(["--kind", "retest"], "1")
        self.assertNotEqual(result.returncode, 0)
        self.assertIn("requires --gate-result", result.stderr)

    def test_gate_result_on_another_kind_is_refused(self):
        result = self.run_l1(["--kind", "rework", "--rework-kind", "rebase", "--gate-result", "10"], "1")
        self.assertNotEqual(result.returncode, 0)
        self.assertIn("--gate-result is valid only for --kind retest", result.stderr)

    def test_a_widening_flag_is_refused(self):
        result = self.run_l1(self.RT + ["--ack-no-pr-required", "because"], "1")
        self.assertNotEqual(result.returncode, 0)
        self.assertIn("--ack-no-pr-required is not valid with --kind retest", result.stderr)


class FooterTests(unittest.TestCase):
    """The posted body: footer fields, and that every reader reads it back."""

    def posted(self, gate_id=10):
        captured = {}

        def fake_comment_body(repo, issue, body):
            captured["body"] = body
            return "https://example/1", 11

        with mock.patch.object(l1_post, "comment_body", fake_comment_body), \
             mock.patch.object(l1_post, "world_checks", lambda *a, **k: ([], [])), \
             mock.patch.object(l1_post, "write_receipt", lambda record: captured.setdefault("receipt", record)), \
             mock.patch.object(l1_post, "record_overlap_rulings", lambda *a, **k: None), \
             mock.patch.object(l1_post, "_afk_toggle", None), \
             mock.patch.object(l1_post, "_tasklist_owed", None):
            l1_post.post_kind("o/r", 7, "retest", RETEST_BODY, SHA, "feat/7-x", retest_gate=gate_id)
        return captured["body"]

    def test_the_footer_carries_kind_sha_and_gate_result(self):
        body = self.posted()
        marker = watch._own_marker(body)
        self.assertIn(f"kind=retest; sha={SHA}; gate-result=10;", marker)
        self.assertIn("body-sha256=", marker)
        self.assertEqual(watch._classify(body), ("l1", "retest"))
        self.assertEqual(_retest.footer_gate_result(body), 10)

    def test_the_posted_retest_is_intact_and_admits_lane1_rebase(self):
        """End to end: the body l1_post posts is the one lane1_rebase admits."""
        at = {"created_at": "2026-11-30T00:00:00Z", "updated_at": "2026-11-30T00:00:00Z"}
        comments = [{"id": 10, "body": gate(10, "FAIL")["body"], **at},
                    {"id": 11, "body": self.posted(), **at}]
        with mock.patch.object(watch, "_fetch_all_comments", return_value=comments), \
             mock.patch.object(lane1_rebase, "repo_slug", return_value="o/r"):
            self.assertEqual(lane1_rebase.newest_lane_marker("/x", 7), "l1.retest")

    def test_without_a_gate_result_the_post_refuses(self):
        with self.assertRaises(SystemExit):
            self.posted(gate_id=None)


class MainWiringTests(unittest.TestCase):
    """harmonic-forge#1694 mechanism G: `l1_post.main()` itself runs the
    retest's Ruling check and its live gate-report checks, and refuses before
    `post_kind`. Every GitHub read and the post are stubbed; deleting either
    `steps.append` for `retest` in `main()` posts and fails these."""

    def run_main(self, comments, body=RETEST_BODY, gate_id=10):
        import check_lane3_ready  # noqa: PLC0415 -- the module refuse_retest imports
        argv = ["l1_post.py", "--kind", "retest", "--issue", "7", "--sha", SHA,
                "--branch", "feat/7-thing", "--file", "/x", "--gate-result", str(gate_id)]
        with mock.patch.object(sys, "argv", argv), mock.patch.dict(os.environ, {"LANE": "1"}), \
                mock.patch.object(l1_post, "resolve_repo", return_value="o/r"), \
                mock.patch.object(l1_post, "apply_project_identity"), \
                mock.patch.object(l1_post, "resolve_sha", return_value=SHA), \
                mock.patch.object(l1_post._preflight, "require", return_value=None), \
                mock.patch.object(l1_post, "regular_body", return_value=body), \
                mock.patch.object(check_lane3_ready, "fetch_comments", return_value=comments), \
                mock.patch.object(l1_post, "record_queue_candidate"), \
                mock.patch.object(l1_post, "post_kind", return_value=("https://example/1", 11)) as post:
            try:
                l1_post.main()
            except SystemExit as exc:
                return str(exc.code), post
        return None, post

    def test_a_valid_retest_posts(self):
        """The control: the same wiring posts a valid retest."""
        refusal, post = self.run_main([gate(10, "FAIL")])
        self.assertIsNone(refusal)
        post.assert_called_once()
        self.assertEqual(post.call_args.kwargs["retest_gate"], 10)

    def test_a_non_retest_ruling_is_refused(self):
        refusal, post = self.run_main(
            [gate(10, "FAIL")], body=RETEST_BODY.replace("Retest (operator", "Reimplement (operator"))
        self.assertIn("must begin with `Retest`", refusal or "")
        post.assert_not_called()

    def test_a_gate_report_that_is_not_the_newest_is_refused(self):
        refusal, post = self.run_main([gate(10, "FAIL"), gate(12, "FAIL")])
        self.assertIn("not the issue's newest", refusal or "")
        post.assert_not_called()

    def test_a_pass_verdict_is_refused(self):
        refusal, post = self.run_main([gate(10, "PASS")])
        self.assertIn("verdict is PASS", refusal or "")
        post.assert_not_called()


class KindTablesTests(unittest.TestCase):
    """AC7: Lane 1's own record, off the Lane 2 and Lane 3 belts."""

    BODY = f"## Retest\n\n<!-- l1-post v1; kind=retest; sha={SHA}; gate-result=10; -->"

    def test_kind_owner_is_lane_1(self):
        self.assertEqual(watch.KIND_OWNER["retest"], "l1")

    def test_no_lane2_or_lane3_belt_emits_it(self):
        """Kill check 12: deleting `KIND_OWNER["retest"]` makes it unowned."""
        lane, detail = watch._classify(self.BODY)
        self.assertEqual((lane, detail), ("l1", "retest"))
        self.assertFalse(watch._owed_to("l2", detail))
        self.assertFalse(watch._owed_to("l3", detail))
        self.assertTrue(watch._owed_to("l1", detail))

    def test_it_queues_to_no_lane(self):
        for lane, kinds in watch.QUEUE_KINDS.items():
            self.assertNotIn("retest", kinds, lane)
        for lane, owes in watch.OWES.items():
            self.assertNotIn("retest", owes, lane)

    def test_never_refuse_posts_attributes_it_to_lane1(self):
        """Kill check 12: dropping `retest` from `L1_KINDS`."""
        sys.path.insert(0, str(ROOT.parent / "precheck"))
        import never_refuse_posts  # noqa: PLC0415
        self.assertIn("retest", never_refuse_posts.L1_KINDS)
        kind, posted_by = never_refuse_posts.marker_fields(self.BODY)
        self.assertEqual(never_refuse_posts.lane_of(kind, posted_by), "LANE1")


if __name__ == "__main__":
    unittest.main()
