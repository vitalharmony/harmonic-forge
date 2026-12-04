#!/usr/bin/env python3
"""Tests for the sticky-wicket receipt (harmonic-forge#997)."""
import datetime
import json
import os
import signal
import sys
import tempfile
import time
import unittest
from pathlib import Path
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parent))

import l1_post  # noqa: E402
import sticky_receipt as sr  # noqa: E402
import watch_lane_posts as belt  # noqa: E402

REPO, ISSUE = "vitalharmony/openclaw-projects", 35


def gate(cid, verdict, sha="abc1234"):
    at = f" at `{sha}`" if sha else ""
    body = (f"## Lane 3 Gate Results — O35\n\n**Verdict:** {verdict}{at}, Tier R.\n"
            "**Finding:** x\n**Next:** y\n\n" + (f"Head-SHA: {sha}\n\n" if sha else "")
            + "<!-- l1-post v1; kind=gate-result; posted-by=LANE3 -->")
    return {"id": cid, "body": body}


def note(cid, text="discussion"):
    return {"id": cid, "body": text}


class ReceiptHome(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        patcher = mock.patch.object(sr, "receipt_dir", return_value=Path(self._tmp.name))
        patcher.start()
        self.addCleanup(patcher.stop)
        self.addCleanup(self._tmp.cleanup)

    def write_receipt(self, verdict="PATCH", through=0, repo=REPO, issue=ISSUE):
        sr.receipt_path(REPO, ISSUE).write_text(json.dumps(
            {"repo": repo, "issue": issue, "verdict": verdict, "through": through}))


class OwedTests(ReceiptHome):
    def test_two_consecutive_fails_are_owed(self):
        self.assertEqual(sr.owed([gate(1, "FAIL (`L3F`)"), note(2), gate(3, "FAIL (`L3F`)")]), (1, 3))

    def test_blocked_counts_as_non_pass(self):
        """O35's two blocked rounds never fired the old FAIL-only trigger."""
        self.assertEqual(sr.owed([gate(1, "BLOCKED (`L3B`)"), gate(2, "BLOCKED (`L3B`)")]), (1, 2))

    def test_an_unreadable_verdict_fails_closed(self):
        self.assertEqual(sr.owed([gate(1, "FAIL"), gate(2, "who knows")]), (1, 2))

    def test_a_pass_between_or_last_is_not_owed(self):
        self.assertIsNone(sr.owed([gate(1, "FAIL"), gate(2, "PASS (`L3P`)")]))
        self.assertIsNone(sr.owed([gate(1, "PASS"), gate(2, "FAIL")]))

    def test_one_result_is_not_owed(self):
        self.assertIsNone(sr.owed([gate(1, "FAIL"), note(2)]))

    def test_a_receipt_through_the_newer_result_covers_it(self):
        comments = [gate(1, "FAIL"), gate(5, "FAIL")]
        self.assertIsNotNone(sr.refusal(REPO, ISSUE, comments))
        self.write_receipt(through=5)
        self.assertIsNone(sr.refusal(REPO, ISSUE, comments))

    def test_a_receipt_through_an_older_result_does_not(self):
        # F1060 preclose: record() refuses an older round, so no live receipt
        # names one. Two NEW rounds after a valid receipt are owed again.
        self.write_receipt(through=1)
        self.assertIsNotNone(sr.refusal(REPO, ISSUE, [gate(1, "FAIL"), gate(5, "FAIL"),
                                                      gate(9, "FAIL")]))

    def test_a_receipt_for_another_issue_does_not(self):
        self.write_receipt(through=5, issue=ISSUE + 1)
        self.assertIsNotNone(sr.refusal(REPO, ISSUE, [gate(1, "FAIL"), gate(5, "FAIL")]))

    def test_the_refusal_names_both_results_and_the_command(self):
        reason = sr.refusal(REPO, ISSUE, [gate(11, "FAIL"), gate(22, "BLOCKED")])
        self.assertIn("issuecomment-11", reason)
        self.assertIn("issuecomment-22", reason)
        self.assertIn("sticky_receipt.py record", reason)
        self.assertIn("--through 22", reason)


class RecordTests(ReceiptHome):
    report_body = "## Sticky-wicket verdict: PATCH\n\nnarrow fix"
    def _gh(self, comments, comment_issue=ISSUE):
        def fake(path):
            if path.endswith("/comments"):
                return comments
            return {"id": 99, "body": self.report_body,
                    "issue_url": f"https://api.github.com/repos/{REPO}/issues/{comment_issue}",
                    "html_url": f"https://github.com/{REPO}/issues/{ISSUE}#issuecomment-99"}
        return mock.patch.object(sr, "_gh_json", side_effect=fake)

    def test_record_requires_through_to_be_a_gate_result(self):
        with self._gh([gate(1, "FAIL"), note(2)]), self.assertRaises(SystemExit):
            sr.record(REPO, ISSUE, "PATCH", 2, "https://github.com/x#issuecomment-99")

    def test_record_requires_the_report_on_the_same_issue(self):
        with self._gh([gate(1, "FAIL")], comment_issue=ISSUE + 1), self.assertRaises(SystemExit):
            sr.record(REPO, ISSUE, "PATCH", 1, "https://github.com/x#issuecomment-99")

    def test_record_refuses_a_report_that_is_not_a_sticky_wicket_verdict(self):
        self.report_body = "## Discussion\n\nnothing about the approach"
        with self._gh([gate(1, "FAIL"), gate(3, "FAIL")]), self.assertRaises(SystemExit):
            sr.record(REPO, ISSUE, "PATCH", 3, "https://github.com/x#issuecomment-99")

    def test_record_refuses_a_report_older_than_the_gate_result(self):
        with self._gh([gate(1, "FAIL"), gate(150, "FAIL")]), self.assertRaises(SystemExit):
            sr.record(REPO, ISSUE, "PATCH", 150, "https://github.com/x#issuecomment-99")

    def test_record_writes_a_receipt_that_covers(self):
        with self._gh([gate(1, "FAIL"), gate(3, "FAIL")]):
            sr.record(REPO, ISSUE, "PATCH", 3, "https://github.com/x#issuecomment-99")
        self.assertTrue(sr.covered(REPO, ISSUE, 3))


class InvocationHistoryTests(ReceiptHome):
    """harmonic-forge#1735 AC3: the receipt keeps every verdict."""

    def setUp(self):
        super().setUp()
        store = tempfile.TemporaryDirectory()
        self.addCleanup(store.cleanup)
        self.store = Path(store.name)
        patcher = mock.patch.dict("os.environ", {"HARMONIC_FORGE_TELEMETRY_STORE": store.name})
        patcher.start()
        self.addCleanup(patcher.stop)

    def _record(self, comments, through, cid):
        def fake(path):
            if path.endswith("/comments"):
                return comments
            return {"id": cid, "body": "## Sticky-wicket verdict: PATCH\n\nnarrow",
                    "issue_url": f"https://api.github.com/repos/{REPO}/issues/{ISSUE}",
                    "html_url": f"https://github.com/{REPO}/issues/{ISSUE}#issuecomment-{cid}"}
        with mock.patch.object(sr, "_gh_json", side_effect=fake):
            return sr.record(REPO, ISSUE, "PATCH", through, f"https://github.com/x#issuecomment-{cid}")

    def test_a_second_record_keeps_the_first_and_covers_with_the_newest(self):
        """Kill check 4: a payload without `invocations` loses the first. The
        second verdict is a repeat fire, so it is Astra's (harmonic-forge#1736)."""
        self._record([gate(1, "FAIL"), gate(3, "FAIL")], 3, 50)
        entry = {"verdict": "PATCH", "through": 70, "family": "astra",
                 "comment_url": f"https://github.com/{REPO}/issues/{ISSUE}#issuecomment-80",
                 "recorded_at": "2026-12-03T00:00:00+00:00"}
        sr._write(REPO, ISSUE, sr.with_invocation(sr.read(REPO, ISSUE), REPO, ISSUE, entry))
        receipt = sr.read(REPO, ISSUE)
        self.assertEqual([e["through"] for e in receipt["invocations"]], [3, 70])
        self.assertEqual((receipt["through"], receipt["verdict"]), (70, "PATCH"))
        self.assertTrue(receipt["comment_url"].endswith("issuecomment-80"))
        self.assertTrue(sr.covered(REPO, ISSUE, 70))

    def test_a_same_family_record_of_a_repeat_fire_is_refused(self):
        """harmonic-forge#1736 AC1: a second fire is recorded only from Astra's
        envelope or the operator's ruling, never a same-family --verdict."""
        self._record([gate(1, "FAIL"), gate(3, "FAIL")], 3, 50)
        with self.assertRaises(SystemExit) as raised:
            self._record([gate(1, "FAIL"), gate(3, "FAIL"), gate(60, "FAIL"), gate(70, "FAIL")], 70, 80)
        self.assertIn("repeat fire", str(raised.exception))
        # Pass-2 row 5: the refusal names the command that exists, not the
        # retired --envelope/--brief.
        self.assertIn("`record --xf`", str(raised.exception))
        self.assertNotIn("--envelope", str(raised.exception))
        self.assertEqual(len(sr.read(REPO, ISSUE)["invocations"]), 1)

    def test_reusing_the_first_url_cannot_rewrite_a_repeat_as_a_first_fire(self):
        """Hostile-author: re-recording the first fire's URL through the new
        round would replace the only entry and erase the history."""
        self._record([gate(1, "FAIL"), gate(3, "FAIL")], 3, 50)
        with self.assertRaises(SystemExit):
            self._record([gate(1, "FAIL"), gate(3, "FAIL"), gate(60, "FAIL"), gate(70, "FAIL")], 70, 50)
        self.assertEqual([e["through"] for e in sr.read(REPO, ISSUE)["invocations"]], [3])

    def test_record_writes_no_telemetry(self):
        """Sticky-wicket PATCH (AC3 narrowed): record writes the receipt only;
        the extractor reads its verdicts through rule 3."""
        self._record([gate(1, "FAIL"), gate(3, "FAIL")], 3, 50)
        self.assertEqual(list(self.store.rglob("*.jsonl")), [])
        self.assertFalse(hasattr(sr, "emit_verdict"))

    def test_rerecording_a_url_replaces_its_entry(self):
        """Pass-1 finding: a corrected --verdict for the same comment replaces
        the entry (main overwrote), never a silent no-op keeping the old one."""
        def fake(path, word):
            if path.endswith("/comments"):
                return [gate(1, "FAIL"), gate(3, "FAIL")]
            return {"id": 50, "body": "## Sticky-wicket verdict: PATCH, not REFORGE",
                    "issue_url": f"https://api.github.com/repos/{REPO}/issues/{ISSUE}",
                    "html_url": f"https://github.com/{REPO}/issues/{ISSUE}#issuecomment-50"}
        for word in ("REFORGE", "PATCH"):
            with mock.patch.object(sr, "_gh_json", side_effect=lambda p, w=word: fake(p, w)):
                sr.record(REPO, ISSUE, word, 3, "https://github.com/x#issuecomment-50")
        receipt = sr.read(REPO, ISSUE)
        self.assertEqual(receipt["verdict"], "PATCH")
        self.assertEqual([e["verdict"] for e in receipt["invocations"]], ["PATCH"])

    def test_recording_the_same_verdict_twice_appends_once(self):
        """Kill check 10: idempotent on comment_url."""
        self._record([gate(1, "FAIL"), gate(3, "FAIL")], 3, 50)
        self._record([gate(1, "FAIL"), gate(3, "FAIL")], 3, 50)
        self.assertEqual(len(sr.read(REPO, ISSUE)["invocations"]), 1)

    def test_a_legacy_receipt_becomes_the_first_entry(self):
        sr.receipt_path(REPO, ISSUE).write_text(json.dumps(
            {"repo": REPO, "issue": ISSUE, "verdict": "REFORGE", "through": 3,
             "comment_url": f"https://github.com/{REPO}/issues/{ISSUE}#issuecomment-40",
             "recorded_at": "2026-11-01T00:00:00+00:00"}))
        receipt = sr.read(REPO, ISSUE)
        self.assertEqual([e["verdict"] for e in sr.invocations(receipt)], ["REFORGE"])
        self.assertTrue(sr.is_repeat(receipt, 70))
        with self.assertRaises(SystemExit):
            self._record([gate(1, "FAIL"), gate(3, "FAIL"), gate(60, "FAIL"), gate(70, "FAIL")], 70, 80)

class ReworkRefusalTests(ReceiptHome):
    """The call site: `l1_post --kind rework` reads the thread and refuses."""

    def _run(self, comments, rc=0):
        result = mock.Mock(returncode=rc, stdout=json.dumps(comments), stderr="")
        return mock.patch.object(l1_post, "run", return_value=result)

    def test_rework_after_two_fails_is_refused(self):
        with self._run([gate(1, "FAIL"), gate(2, "FAIL")]), self.assertRaises(SystemExit):
            l1_post.validate_sticky_wicket(REPO, ISSUE)

    def test_rework_after_a_pass_posts(self):
        with self._run([gate(1, "FAIL"), gate(2, "PASS")]):
            l1_post.validate_sticky_wicket(REPO, ISSUE)

    def test_an_unreadable_thread_refuses(self):
        with self._run([], rc=1), self.assertRaises(SystemExit):
            l1_post.validate_sticky_wicket(REPO, ISSUE)

    def test_every_kind_that_hands_work_forward_is_checked(self):
        self.assertEqual(set(l1_post.STICKY_CHECKED_KINDS),
                         {"rework", "handoff", "ready-for-l3", "ae", "sweep", "ae-and-sweep"})


class MainCallSiteTests(ReceiptHome):
    """Sticky-wicket PATCH: drive `l1_post.main()` itself, so a check removed from
    the call site turns these red."""

    def _main(self, kind, comments):
        argv = ["l1_post.py", "--repo", REPO, "--issue", str(ISSUE), "--kind", kind,
                "--sha", "deadbeef", "--branch", "feat/35-x", "--file", "/dev/null"]
        if kind == "rework":
            argv += ["--rework-kind", "correction"]  # harmonic-forge#1247
        result = mock.Mock(returncode=0, stdout=json.dumps(comments), stderr="")
        with mock.patch.object(sys, "argv", argv), \
                mock.patch.object(l1_post, "resolve_sha", return_value="deadbeef"), \
                mock.patch.object(l1_post, "regular_body", return_value="body"), \
                mock.patch.object(l1_post, "reject_reserved_marker"), \
                mock.patch.object(l1_post, "validate_lead"), \
                mock.patch.object(l1_post, "validate_milestone_current"), \
                mock.patch.object(l1_post, "run", return_value=result), \
                mock.patch.object(l1_post, "post_kind",
                                  return_value=("https://example/1", 1)) as post, \
                mock.patch.object(l1_post, "record_queue_candidate"):
            try:
                l1_post.main()
            except SystemExit:
                return post, True
        return post, False

    def test_rework_and_ready_for_l3_are_refused_before_posting(self):
        for kind in ("rework", "ready-for-l3"):
            with self.subTest(kind=kind):
                post, refused = self._main(kind, [gate(1, "FAIL"), gate(2, "BLOCKED")])
                self.assertTrue(refused)
                post.assert_not_called()

    def test_a_covering_receipt_lets_the_post_through(self):
        self.write_receipt(through=2)
        post, refused = self._main("rework", [gate(1, "FAIL"), gate(2, "BLOCKED")])
        self.assertFalse(refused)
        post.assert_called_once()

    def test_the_late_recheck_sits_immediately_before_the_post(self):
        """The world checks inside `_post_kind` are long; a result landing meanwhile
        must be seen, so the check is repeated right before `comment_body`."""
        source = Path(l1_post.__file__).read_text()
        late = source.index("        validate_sticky_wicket(repo, issue, kind=kind, sha=sha, rework_kind=rework_kind)\n")
        self.assertLess(late, source.index("    url, comment_id = comment_body(repo, issue"))
        self.assertGreater(late, source.index("def _post_kind("))


class BeltEventTests(ReceiptHome):
    def _queue(self, comments):
        with mock.patch.object(belt, "_fetch_all_comments", return_value=comments), \
                mock.patch.object(belt, "_issue_meta", return_value=("open", set(), None)), \
                mock.patch.object(belt, "_active_milestones", return_value=None):
            return belt.discover_queue(REPO, "l1", {ISSUE})[0]

    def test_discover_queue_emits_the_event_for_lane_1(self):
        """The call site, not just the helper."""
        self.assertEqual(self._queue([gate(1, "FAIL"), gate(2, "FAIL")]),
                         {ISSUE: "gate-result owes=sticky-wicket"})

    def test_an_owed_plan_review_is_not_hidden_by_the_trigger(self):
        plan = {"id": 3, "body": "## Plan\n\n<!-- l1-post v1; kind=plan; posted-by=LANE2 -->"}
        self.assertEqual(self._queue([gate(1, "FAIL"), gate(2, "FAIL"), plan]),
                         {ISSUE: "plan owes=plan-review"})

    def test_a_covered_trigger_owes_the_fail_review_not_a_verdict(self):
        """harmonic-forge#1099: once a receipt covers the pair, the newest FAIL
        still owes Lane 1 its review (`fail-review`) until Lane 1's own post
        (the rework) is newest; then nothing is queued to Lane 1."""
        self.write_receipt(through=2)
        self.assertEqual(self._queue([gate(1, "FAIL"), gate(2, "FAIL")]),
                         {ISSUE: "gate-result owes=fail-review"})
        self.assertEqual(self._queue([gate(1, "FAIL"), gate(2, "FAIL"), rework(3)]), {})

    def test_owed_and_uncovered_is_a_lane_1_event(self):
        comments = [gate(1, "FAIL"), gate(2, "FAIL")]
        self.assertTrue(belt._sticky_wicket_owed(REPO, ISSUE, comments))
        self.write_receipt(through=2)
        self.assertFalse(belt._sticky_wicket_owed(REPO, ISSUE, comments))

    def test_the_event_owes_sticky_wicket(self):
        self.assertEqual(belt.STICKY_OWES, "sticky-wicket")



class SameShaRetryTests(ReceiptHome):
    """harmonic-forge#1019: a BLOCKED pair at one SHA exempts an AE/sweep on that SHA."""

    def blocked(self, cid, sha="3f4747e2742fa83f"):
        return gate(cid, "BLOCKED (`L3B`)", sha)

    def test_ae_same_sha_retry_posts(self):
        comments = [self.blocked(1), self.blocked(2)]
        for kind in ("ae", "sweep", "ae-and-sweep"):
            with self.subTest(kind=kind):
                self.assertIsNone(sr.refusal(REPO, ISSUE, comments, kind=kind,
                                             attested_sha="3f4747e2742fa83f82645561584060a4501f60bc"))

    def test_third_same_sha_block_refused(self):
        comments = [self.blocked(1), self.blocked(2), self.blocked(3)]
        self.assertIsNotNone(sr.refusal(REPO, ISSUE, comments, kind="ae",
                                        attested_sha="3f4747e2742fa83f"))

    def test_ae_different_sha_refused(self):
        comments = [self.blocked(1), self.blocked(2)]
        self.assertIsNotNone(sr.refusal(REPO, ISSUE, comments, kind="ae", attested_sha="deadbeef"))

    def test_blocked_pair_at_different_shas_refused(self):
        comments = [self.blocked(1, "aaaa111"), self.blocked(2, "bbbb222")]
        self.assertIsNotNone(sr.refusal(REPO, ISSUE, comments, kind="ae", attested_sha="bbbb222"))

    def test_missing_sha_pair_refused(self):
        comments = [gate(1, "BLOCKED (`L3B`)", sha=None), self.blocked(2)]
        self.assertIsNotNone(sr.refusal(REPO, ISSUE, comments, kind="ae",
                                        attested_sha="3f4747e2742fa83f"))

    def test_rework_after_blocked_pair_refused(self):
        comments = [self.blocked(1), self.blocked(2)]
        for kind in ("rework", "handoff", "ready-for-l3"):
            with self.subTest(kind=kind):
                self.assertIsNotNone(sr.refusal(REPO, ISSUE, comments, kind=kind,
                                                attested_sha="3f4747e2742fa83f"))

    def test_fail_blocked_pair_refused(self):
        comments = [gate(1, "FAIL (`L3F`)", "3f4747e2742fa83f"), self.blocked(2)]
        self.assertIsNotNone(sr.refusal(REPO, ISSUE, comments, kind="ae",
                                        attested_sha="3f4747e2742fa83f"))

    def test_the_call_site_passes_kind_and_sha(self):
        result = mock.Mock(returncode=0, stdout=json.dumps([self.blocked(1), self.blocked(2)]), stderr="")
        with mock.patch.object(l1_post, "run", return_value=result):
            l1_post.validate_sticky_wicket(REPO, ISSUE, kind="ae", sha="3f4747e2742fa83f")
            with self.assertRaises(SystemExit):
                l1_post.validate_sticky_wicket(REPO, ISSUE, kind="rework", sha="3f4747e2742fa83f")

    def test_belt_silent_for_same_sha_retry(self):
        self.assertFalse(belt._sticky_wicket_owed(REPO, ISSUE, [self.blocked(1), self.blocked(2)]))

    def test_belt_emits_for_a_fail_pair(self):
        self.assertTrue(belt._sticky_wicket_owed(REPO, ISSUE, [gate(1, "FAIL"), gate(2, "FAIL")]))

    def test_belt_emits_for_a_third_same_sha_block(self):
        self.assertTrue(belt._sticky_wicket_owed(
            REPO, ISSUE, [self.blocked(1), self.blocked(2), self.blocked(3)]))

    def test_third_block_with_unreadable_sha_refused(self):
        comments = [gate(1, "BLOCKED (`L3B`)", sha=None), self.blocked(2), self.blocked(3)]
        self.assertIsNotNone(sr.refusal(REPO, ISSUE, comments, kind="ae",
                                        attested_sha="3f4747e2742fa83f"))
        self.assertTrue(belt._sticky_wicket_owed(REPO, ISSUE, comments))

    def test_a_short_sha_cannot_bridge_two_full_shas(self):
        comments = [self.blocked(1, "abcdef0" + "1" * 33), self.blocked(2, "abcdef0")]
        self.assertIsNotNone(sr.refusal(REPO, ISSUE, comments, kind="ae",
                                        attested_sha="abcdef0" + "2" * 33))
        self.assertIsNone(sr.refusal(REPO, ISSUE, comments, kind="ae",
                                     attested_sha="abcdef0" + "1" * 33))


    def test_undecidable_third_newest_refused(self):
        for third in (gate(1, "who knows", "3f4747e2742fa83f"),
                      gate(1, "BLOCKED (`L3B`)", "3F4747E2742FA83F"),
                      gate(1, "BLOCKED (`L3B`)", "3f47")):
            with self.subTest(third=third["body"][:60]):
                comments = [third, self.blocked(2), self.blocked(3)]
                self.assertIsNotNone(sr.refusal(REPO, ISSUE, comments, kind="ae",
                                                attested_sha="3f4747e2742fa83f"))
                self.assertTrue(belt._sticky_wicket_owed(REPO, ISSUE, comments))

    def test_decidably_other_third_newest_stays_exempt(self):
        for third in (gate(1, "PASS (`L3P`)", "3f4747e2742fa83f"), gate(1, "FAIL (`L3F`)", "3f4747e2742fa83f"),
                      gate(1, "BLOCKED (`L3B`)", "aaaa1111")):
            with self.subTest(third=third["body"][:60]):
                comments = [third, self.blocked(2), self.blocked(3)]
                self.assertIsNone(sr.refusal(REPO, ISSUE, comments, kind="ae",
                                             attested_sha="3f4747e2742fa83f"))

    def test_uppercase_attested_sha_matches(self):
        self.assertIsNone(sr.refusal(REPO, ISSUE, [self.blocked(1), self.blocked(2)], kind="ae",
                                     attested_sha="3F4747E2742FA83F"))


    def test_an_uppercase_pair_is_read_as_the_same_sha(self):
        comments = [self.blocked(1, "3F4747E2742FA83F"), self.blocked(2, "3F4747E2742FA83F")]
        self.assertIsNone(sr.refusal(REPO, ISSUE, comments, kind="ae",
                                     attested_sha="3f4747e2742fa83f"))


def rework(cid):
    return {"id": cid, "body": f"## Rework: O35 — x\n\n**Finding:** f\n**Next:** n\n\n"
                                f"<!-- l1-post v1; kind=rework; sha=abc1234; body-sha256=0 -->"}


def done(cid):
    return {"id": cid, "body": "## L2D\n\n<!-- l1-post v1; kind=completion; posted-by=LANE2 -->"}


class RoundTests(ReceiptHome):
    """harmonic-forge#1060: Lane 1 reworks are rounds too."""

    def refused(self, comments, kind="rework"):
        return sr.refusal(REPO, ISSUE, comments, kind=kind)

    def test_h2419_pass_rework_then_rework_is_refused(self):
        reason = self.refused([gate(1, "PASS"), rework(2), done(3)])
        self.assertIsNotNone(reason)
        self.assertIn("issuecomment-2", reason)
        self.assertIn("--through 2", reason)

    def test_h2416_rework_then_rework_with_no_gate_is_refused(self):
        # The real interleaving: completion, ready-for-l3 and spec between them.
        self.assertIsNotNone(self.refused([done(1), rework(2), done(3), note(4, "ready"),
                                           note(5, "spec")]))

    def test_first_rework_after_a_pass_posts(self):
        self.assertIsNone(self.refused([gate(1, "PASS"), done(2)]))

    def test_a_fail_and_its_rework_are_one_round(self):
        self.assertIsNone(self.refused([gate(1, "FAIL")]))
        self.assertIsNone(sr.owed([gate(1, "FAIL"), rework(2), done(3)]))

    def test_fail_rework_fail_then_rework_is_refused(self):
        self.assertIsNotNone(self.refused([gate(1, "FAIL"), rework(2), done(3), gate(4, "FAIL")]))

    def test_rework_completion_fail_then_rework_is_refused(self):
        # Pitch finding 2, literal reading: a declined completion then a FAIL.
        self.assertIsNotNone(self.refused([rework(1), done(2), gate(3, "FAIL")]))

    def test_receipt_through_the_newest_rework_covers(self):
        comments = [gate(1, "PASS"), rework(2), done(3)]
        self.write_receipt(through=2)
        self.assertIsNone(self.refused(comments))

    def test_receipt_resets_the_count(self):
        comments = [gate(1, "FAIL"), gate(2, "FAIL"), rework(3), done(4)]
        self.write_receipt(through=2)
        self.assertIsNone(self.refused(comments))

    def test_receipt_resets_so_one_new_fail_owes_nothing(self):
        # Only the reset explains this: `covered` alone (through 2 < 5) would refuse.
        comments = [gate(1, "FAIL"), gate(2, "FAIL"), rework(3), done(4), gate(5, "FAIL")]
        self.write_receipt(through=2)
        self.assertIsNone(self.refused(comments))

    def test_ready_for_l3_after_pass_and_one_rework_posts(self):
        comments = [gate(1, "PASS"), rework(2), done(3)]
        self.assertIsNone(self.refused(comments, kind="ready-for-l3"))
        self.assertIsNone(self.refused(comments, kind="ae"))

    def test_existing_two_reworks_owe_for_every_kind_and_the_belt(self):
        comments = [gate(1, "PASS"), rework(2), done(3), rework(4)]
        self.assertEqual(sr.owed(comments), (2, 4))
        self.assertIsNotNone(self.refused(comments, kind="ready-for-l3"))

    def test_record_accepts_a_rework_id(self):
        comments = [gate(1, "PASS"), rework(2)]
        with mock.patch.object(sr, "_gh_json", side_effect=lambda path: comments
                               if path.endswith("/comments") else {
                                   "id": 9, "issue_url": f"https://x/repos/{REPO}/issues/{ISSUE}",
                                   "body": "## Sticky-wicket\nVerdict: PATCH",
                                   "html_url": "u"}):
            sr.record(REPO, ISSUE, "PATCH", 2, "https://x/issues/1#issuecomment-9")
        self.assertEqual(sr.read(REPO, ISSUE)["through"], 2)


def relay(cid):
    return {"id": cid, "body": f"## L1 — rework, O35\n\n**Finding:** f\n**Next:** n\n\n"
                                f"<!-- l1-post v1; kind=rework; sha=abc1234; rework=relay; body-sha256=0 -->"}


def correction(cid):
    return {"id": cid, "body": f"## L1 — rework, O35\n\n**Finding:** f\n**Next:** n\n\n"
                                f"<!-- l1-post v1; kind=rework; sha=abc1234; rework=correction; body-sha256=0 -->"}


class RelayTests(ReceiptHome):
    """harmonic-forge#1354: a relay rework is no round and answers no gate."""

    def test_ac2_relays_after_a_pass_owe_nothing(self):
        thread = [gate(1, "PASS"), relay(2), relay(3)]
        self.assertIsNone(sr.owed(thread, posting="rework", posting_rework_kind="relay"))
        self.assertIsNone(sr.refusal(REPO, ISSUE, thread, kind="rework", rework_kind="relay"))

    def test_ac2_corrections_still_owe(self):
        thread = [gate(1, "PASS"), correction(2)]
        self.assertIsNotNone(sr.refusal(REPO, ISSUE, thread, kind="rework", rework_kind="correction"))

    def test_ac2_posting_relay_is_not_counted(self):
        thread = [gate(1, "PASS"), correction(2)]
        self.assertIsNone(sr.refusal(REPO, ISSUE, thread, kind="rework", rework_kind="relay"))

    def test_ac3_a_relay_does_not_answer_a_fail(self):
        thread = [gate(1, "FAIL"), relay(2)]
        self.assertIsNone(sr.refusal(REPO, ISSUE, thread, kind="rework", rework_kind="correction"))

    def test_ac3_a_relay_is_not_a_round_in_rounds(self):
        self.assertEqual(sr.rounds([gate(1, "PASS"), relay(2), relay(3)]), [(1, True, "gate")])

    def test_a_quoted_relay_footer_does_not_count(self):
        # The quoted relay footer comes FIRST, so a reader that takes the first
        # `rework=` match anywhere in the body (no own-footer filter) reads relay.
        body = "> <!-- l1-post v1; kind=rework; rework=relay; -->\n\n" + correction(2)["body"]
        self.assertEqual(sr.rework_kind(body), "correction")
        self.assertEqual(sr.rounds([gate(1, "PASS"), {"id": 2, "body": body}])[-1], (2, False, "rework"))

    def test_a_fenced_relay_footer_after_the_own_footer_does_not_count(self):
        """Cross-family finding, pass 1: a fenced copy after the real footer."""
        body = correction(2)["body"] + "\n\n```\n<!-- l1-post v1; kind=rework; rework=relay; -->\n```\n"
        self.assertEqual(sr.rework_kind(body), "correction")
        self.assertEqual(sr.rounds([gate(1, "PASS"), {"id": 2, "body": body}])[-1], (2, False, "rework"))

    def test_rework_kind_agrees_with_the_classifier_marker(self):
        """Sticky-wicket PATCH (pass 2): the rework kind is read from the same
        marker the classifier reads, so the two can never disagree."""
        relay_line = "<!-- l1-post v1; kind=rework; rework=relay; -->"
        real = correction(2)["body"]
        bodies = {
            "indented relay after the real footer": real + "\n\n    " + relay_line + "\n",
            "relay after an unclosed fence": real + "\n\n```\n" + relay_line + "\n",
            "fenced relay after the real footer": real + "\n\n```\n" + relay_line + "\n```\n",
            "quoted relay before the real footer": "> " + relay_line + "\n\n" + real,
        }
        for name, body in bodies.items():
            with self.subTest(name=name):
                marker = belt._own_marker(body) or ""
                expected = "relay" if "rework=relay" in marker else "correction"
                # The invariant: the rework kind is the own marker's, never another copy's.
                self.assertEqual(sr.rework_kind(body), expected)
                self.assertEqual(belt._classify(body), ("l1", "rework"))
        # Every case the classifier strips (indented, fenced, quoted) reads correction.
        for name in ("indented relay after the real footer", "fenced relay after the real footer",
                     "quoted relay before the real footer"):
            with self.subTest(stripped=name):
                self.assertEqual(sr.rework_kind(bodies[name]), "correction")
        self.assertEqual(sr.rework_kind(relay(3)["body"]), "relay")

    def test_the_belt_owes_no_sticky_wicket_on_relays(self):
        self.assertFalse(belt._sticky_wicket_owed(REPO, ISSUE, [gate(1, "PASS"), relay(2), relay(3)]))

    def test_ac1_relay_is_an_accepted_rework_kind(self):
        self.assertIn("relay", l1_post.REWORK_KINDS)


def rebase(cid):
    return {"id": cid, "body": f"## L1 — rework, O35\n\n**Finding:** f\n**Next:** n\n\n"
                                f"<!-- l1-post v1; kind=rework; sha=abc1234; rework=rebase; body-sha256=0 -->"}


class RebaseTests(ReceiptHome):
    """harmonic-forge#1359: a rebase rework is no round and answers no gate, like relay."""

    def test_posting_rebase_after_one_correction_owes_nothing(self):
        thread = [gate(1, "PASS"), correction(2)]
        self.assertIsNone(sr.refusal(REPO, ISSUE, thread, kind="rework", rework_kind="rebase"))

    def test_a_posted_rebase_is_not_a_round(self):
        thread = [gate(1, "PASS"), correction(2), rebase(3)]
        self.assertIsNone(sr.refusal(REPO, ISSUE, thread, kind="rework", rework_kind="relay"))

    def test_two_corrections_still_owe(self):
        thread = [gate(1, "PASS"), correction(2)]
        self.assertIsNotNone(sr.refusal(REPO, ISSUE, thread, kind="rework", rework_kind="correction"))

    def test_a_rebase_does_not_answer_a_fail(self):
        thread = [gate(1, "FAIL"), rebase(2)]
        self.assertIsNone(sr.refusal(REPO, ISSUE, thread, kind="rework", rework_kind="correction"))
def signed(text, fields):
    """An l1_post-shaped body: `text`, then a footer whose body-sha256 covers it."""
    import hashlib  # noqa: PLC0415
    digest = hashlib.sha256(text.rstrip("\n").encode()).hexdigest()
    return text.rstrip("\n") + f"\n\n<!-- l1-post v1; {fields}; body-sha256={digest} -->"


REAL = signed("## L1 — rework, O35\n\n**Finding:** f\n**Next:** n", "kind=rework; sha=abc1234; rework=correction")
COPY = "<!-- l1-post v1; kind=rework; sha=abc1234; rework=relay; body-sha256=" + "0" * 64 + " -->"
ISSUE_EXAMPLE = REAL + "\n\n```\n" + COPY


class ProvenanceTests(ReceiptHome):
    """harmonic-forge#1358 (operator rulings C, then A): the own footer is the last
    visible one whose body-sha256 verifies against the text above it."""

    def test_a_ac1_issue_example_reads_its_real_footer_everywhere(self):
        self.assertIn("rework=correction", belt._own_marker(ISSUE_EXAMPLE))
        self.assertEqual(belt._classify(ISSUE_EXAMPLE), ("l1", "rework"))
        self.assertEqual(sr.rework_kind(ISSUE_EXAMPLE), "correction")
        thread = [gate(1, "PASS"), {"id": 2, "body": ISSUE_EXAMPLE}]
        self.assertEqual([r[0] for r in sr.rounds(thread)], [1, 2])

    def test_a_ac1_verify_body_sha256_rejects_the_issue_example(self):
        import check_lane3_ready as clr  # noqa: PLC0415
        self.assertFalse(clr.verify_body_sha256({"body": ISSUE_EXAMPLE}))
        self.assertTrue(clr.verify_body_sha256({"body": REAL}))

    def test_b_an_unedited_post_verifies_and_reads_its_kind(self):
        self.assertEqual(belt._classify(REAL), ("l1", "rework"))
        self.assertEqual(sr.rework_kind(REAL), "correction")

    def test_c_a_footer_with_no_digest_reads_as_today(self):
        body = "## Note\n\ntext\n\n<!-- l1-post v1; kind=discussion; posted-by=LANE1 -->"
        self.assertEqual(belt._classify(body), ("l1", "discussion"))

    def test_d_ac2_real_footer_after_a_stray_unclosed_fence_still_reads(self):
        body = signed("## L1 — rework, O35\n\n```\nstray, never closed\n\n**Next:** n",
                      "kind=rework; sha=abc1234; rework=relay")
        self.assertEqual(belt._classify(body), ("l1", "rework"))
        self.assertEqual(sr.rework_kind(body), "relay")

    def test_f_an_edited_single_footer_post_reads_no_footer(self):
        edited = REAL.replace("**Finding:** f", "**Finding:** f, edited")
        self.assertIsNone(belt._own_marker(edited))
        self.assertIsNone(belt._classify(edited))
        l2 = signed("## L2D — x\n\nwork done", "kind=completion; posted-by=LANE2").replace("work done", "edited")
        self.assertIsNone(belt._own_marker(l2))
        self.assertEqual(belt._classify(l2)[0], "l2")  # falls back to its heading

    def test_f_an_edited_relay_or_rebase_is_still_no_round(self):
        for kind in ("relay", "rebase"):
            with self.subTest(kind=kind):
                body = signed("## L1 — rework, O35\n\n**Finding:** f\n**Next:** n",
                              f"kind=rework; sha=abc1234; rework={kind}").replace("**Finding:** f", "**Finding:** f, edited")
                self.assertIsNone(belt._classify(body))
                self.assertEqual(sr.rounds([gate(1, "PASS"), {"id": 2, "body": body}]), [(1, True, "gate")])
                self.assertEqual(sr._open_rounds([gate(1, "FAIL"), {"id": 2, "body": body}], None), ([1], True))

    def test_a_digestless_footer_appended_to_an_edited_body_fails_verify(self):
        import check_lane3_ready as clr  # noqa: PLC0415
        edited = REAL.replace("**Finding:** f", "**Finding:** f, edited") + "\n\n<!-- l1-post v1; kind=discussion -->"
        self.assertFalse(clr.verify_body_sha256({"body": edited}))
        plain = "## Note\n\ntext\n\n<!-- l1-post v1; kind=discussion; posted-by=LANE1 -->"
        self.assertTrue(clr.verify_body_sha256({"body": plain}))

    def test_walk_back_never_takes_a_digestless_example_marker(self):
        body = signed("## L1 — rework, O35\n\nSee `<!-- l1-post v1; kind=discussion -->`.\n\n**Finding:** f",
                      "kind=rework; sha=abc1234; rework=correction")
        edited = body.replace("**Finding:** f", "**Finding:** f2")
        self.assertIsNone(belt._own_marker(edited))
        self.assertEqual(sr.rounds([gate(1, "PASS"), {"id": 2, "body": edited}]),
                         [(1, True, "gate"), (2, False, "rework")])

    def test_f_an_edited_l1_rework_still_counts_as_a_round(self):
        edited = REAL.replace("**Finding:** f", "**Finding:** f, edited")
        thread = [gate(1, "PASS"), {"id": 2, "body": edited}]
        self.assertEqual(sr.rounds(thread), [(1, True, "gate"), (2, False, "rework")])


class F1060PrecloseTests(ReceiptHome):
    """F1060 preclose pass 1: record() names the newest round; the belt agrees."""

    def _gh(self, comments, report_id=99, through=None):
        def fake(path):
            if path.endswith("/comments"):
                return comments
            return {"id": report_id, "issue_url": f"https://x/repos/{REPO}/issues/{ISSUE}",
                    "body": "## Sticky-wicket\nVerdict: PATCH", "html_url": "u"}
        return mock.patch.object(sr, "_gh_json", side_effect=fake)

    def test_record_refuses_an_older_round_of_the_owed_pair(self):
        comments = [gate(1, "FAIL"), gate(2, "FAIL")]
        with self._gh(comments), self.assertRaises(SystemExit) as ctx:
            sr.record(REPO, ISSUE, "PATCH", 1, "https://x/issues/1#issuecomment-99")
        self.assertIn("newest round", str(ctx.exception))
        self.assertIsNotNone(sr.refusal(REPO, ISSUE, comments, kind="rework"))

    def test_ac3_legacy_older_round_shape_cannot_be_written(self):
        # Sticky-wicket 6236471988 (b): AC3's read side trusts `through` as a
        # reset, so the guard is record(). This is the legacy shape the old
        # record() accepted (FAIL 1, FAIL 5, --through 1); it must be refused.
        comments = [gate(1, "FAIL"), gate(5, "FAIL")]
        with self._gh(comments), self.assertRaises(SystemExit):
            sr.record(REPO, ISSUE, "PATCH", 1, "https://x/issues/1#issuecomment-99")
        self.assertIsNone(sr.read(REPO, ISSUE))
        self.assertIsNotNone(sr.refusal(REPO, ISSUE, comments, kind="rework"))

    def test_record_accepts_the_newest_round(self):
        comments = [gate(1, "FAIL"), gate(2, "FAIL")]
        with self._gh(comments):
            sr.record(REPO, ISSUE, "PATCH", 2, "https://x/issues/1#issuecomment-99")
        self.assertIsNone(sr.refusal(REPO, ISSUE, comments, kind="rework"))

    def test_belt_wakes_for_a_rework_only_pair(self):
        comments = [gate(1, "PASS"), rework(2), done(3), rework(4)]
        self.assertTrue(belt._sticky_wicket_owed(REPO, ISSUE, comments))

    def test_belt_honors_the_receipt_reset(self):
        comments = [gate(1, "FAIL"), gate(2, "FAIL"), rework(3), done(4), gate(5, "FAIL")]
        self.write_receipt(through=2)
        self.assertFalse(belt._sticky_wicket_owed(REPO, ISSUE, comments))

    def test_same_sha_exemption_ignores_a_pair_with_reworks(self):
        sha = "abc1234"
        comments = [gate(1, "PASS", sha), gate(2, "BLOCKED (`L3B`)", sha),
                    gate(3, "BLOCKED (`L3B`)", sha), rework(4), done(5), rework(6)]
        # Rework 4 answers BLOCKED 3; rework 6 is a new round, so the pair is (3, 6).
        self.assertTrue(belt._sticky_wicket_owed(REPO, ISSUE, comments))
        self.assertIsNotNone(sr.refusal(REPO, ISSUE, comments, kind="ae", attested_sha=sha))



# harmonic-forge#1115: these tests drive l1_post, not the dry-run preflight
# gate (test_l1_post_dry_run.py owns that). With no session id the gate does
# not apply, so the outcome cannot depend on the caller's
# CLAUDE_CODE_SESSION_ID (set in any Claude session and in kill_check runs).
# Child processes inherit the stripped environment.
import os as _os  # noqa: E402
from unittest import mock as _session_mock  # noqa: E402

_NO_SESSION_PATCH = _session_mock.patch.dict(_os.environ)
# harmonic-forge#1291 (operator ruling 2026-11-19): a blank session is the
# no-session bucket, never a skip, so removing the session id no longer
# turns the precheck off. Stub the tool-side check for this module instead.
_PREFLIGHT_PATCH = _session_mock.patch("_preflight.require", return_value=None)


def setUpModule():  # noqa: N802
    _NO_SESSION_PATCH.start()
    _os.environ.pop("CLAUDE_CODE_SESSION_ID", None)
    _PREFLIGHT_PATCH.start()


def tearDownModule():  # noqa: N802
    _PREFLIGHT_PATCH.stop()
    _NO_SESSION_PATCH.stop()


ASTRA = "gpt-6.2-astra"
BRIEF = "# Sticky-wicket repeat-fire brief\n\nfixture\n"
#: A pending entry recorded long before its deadline (timeout + kill grace).
STALE = "2026-12-01T00:00:00+00:00"


def gate_at(cid, verdict, at="2026-12-03T10:00:00Z"):
    return {**gate(cid, verdict), "created_at": at}


def write_envelope(out, *, verdict="refuted", status="ok", model=ASTRA, call="call-1",
                   assumptions=None, records=1, head=None):
    record = {"family": "codex", "posture": "verify", "status": status,
              "exit_code": 0 if status == "ok" else 1, "caller_family": "claude",
              "target_family": "codex", "verify_model": model,
              "report": {"summary": "s", "findings": [],
                         "assumptions": assumptions if assumptions is not None
                         else [{"id": "1", "verdict": verdict, "evidence": "e"}]},
              "binding": {"call_id": call, "head_sha": head}}
    Path(out).write_text("\n".join(json.dumps(record) for _ in range(records)) + "\n")


class RepeatFireTests(ReceiptHome):
    """harmonic-forge#1736 reforge epoch 1: `record --xf` owns Astra's call."""

    THREAD = [gate_at(1, "FAIL"), gate_at(3, "FAIL"), gate_at(60, "FAIL"),
              gate_at(70, "FAIL", "2026-12-03T11:00:00Z")]

    def setUp(self):
        super().setUp()
        import subprocess  # noqa: PLC0415
        store = tempfile.TemporaryDirectory()
        self.addCleanup(store.cleanup)
        self.tmp = Path(store.name)
        env = mock.patch.dict("os.environ", {"HARMONIC_FORGE_TELEMETRY_STORE": str(self.tmp / "tel")})
        env.start()
        self.addCleanup(env.stop)
        self.repo = self.tmp / "checkout"
        self.repo.mkdir()
        for argv in (["init", "-q"], ["-c", "user.name=t", "-c", "user.email=t@t", "commit", "-q",
                                      "--allow-empty", "-m", "m"]):
            subprocess.run(["git", *argv], cwd=self.repo, check=True, capture_output=True)
        self.head = subprocess.run(["git", "rev-parse", "HEAD"], cwd=self.repo, check=True,
                                   capture_output=True, text=True).stdout.strip()
        first = {"verdict": "PATCH", "through": 3, "family": "claude",
                 "comment_url": f"https://github.com/{REPO}/issues/{ISSUE}#issuecomment-50",
                 "recorded_at": "2026-12-01T00:00:00+00:00"}
        sr._write(REPO, ISSUE, sr.with_invocation(None, REPO, ISSUE, first))
        self.next_envelope = {}
        self.calls = 0
        self.during_call = None
        self.comment_body = None
        sr._lane_path()
        import build_cross_family_brief as builder  # noqa: PLC0415
        self.builder = builder
        sys.path.insert(0, str(Path(sr.__file__).resolve().parent.parent / "models"))
        import resolve_model  # noqa: PLC0415
        for target, attr, value in ((builder, "sticky_brief", lambda *a, **k: BRIEF),
                                    (resolve_model, "resolve", lambda family: ASTRA),
                                    (sr, "_run_call", self._fake_call)):
            patcher = mock.patch.object(target, attr, side_effect=value)
            patcher.start()
            self.addCleanup(patcher.stop)

    def _fake_call(self, script, args, astra):
        self.calls += 1
        self.assertEqual(astra, ASTRA)
        self.call_cwd = args[args.index("--cwd") + 1]
        if self.during_call:
            self.during_call()
        if self.next_envelope is not None:
            write_envelope(args[args.index("--out") + 1], **{"head": self.head, **self.next_envelope})

    def _gh(self, path):
        if path.endswith("/comments"):
            return self.THREAD
        if "/pulls/" in path:
            return {"state": "open",
                    "title": f"Fix it (openclaw-projects#{ISSUE})", "body": "", "head": {"sha": self.head},
                    "base": {"repo": {"full_name": REPO}, "sha": "0" * 40}}
        body = self.comment_body or "## Sticky-wicket verdict (Astra): PATCH, call call-1"
        return {"id": 99, "body": body,
                "issue_url": f"https://api.github.com/repos/{REPO}/issues/{ISSUE}",
                "html_url": f"https://github.com/{REPO}/issues/{ISSUE}#issuecomment-99"}

    def xf(self, same="PATCH"):
        with mock.patch.object(sr, "_gh_json", side_effect=self._gh):
            return sr.record_xf(REPO, ISSUE, 70, pr=7, repo_dir=str(self.repo), same_family=same)

    def attach(self):
        with mock.patch.object(sr, "_gh_json", side_effect=self._gh):
            return sr.record_attach(REPO, ISSUE, 70, "https://github.com/x#issuecomment-99")

    def refused(self):
        return [e for e in sr.read(REPO, ISSUE).get("refused") or [] if e.get("through") == 70]

    def test_kc1_a_same_family_verdict_never_covers_a_repeat(self):
        entry = {"verdict": "PATCH", "through": 70, "family": "claude",
                 "comment_url": f"https://github.com/{REPO}/issues/{ISSUE}#issuecomment-80",
                 "recorded_at": "2026-12-03T00:00:00+00:00"}
        sr._write(REPO, ISSUE, sr.with_invocation(sr.read(REPO, ISSUE), REPO, ISSUE, entry))
        self.assertFalse(sr.covered(REPO, ISSUE, 70))
        self.assertTrue(sr.covered(REPO, ISSUE, 3), "a first fire is unchanged")

    def test_r10_astras_verdict_covers_only_once_attached(self):
        status, message = self.xf()
        self.assertEqual(status, 0, message)
        entry = sr.invocations(sr.read(REPO, ISSUE))[-1]
        self.assertEqual((entry["family"], entry["verdict"], entry["call_id"]), ("astra", "PATCH", "call-1"))
        self.assertFalse(sr.covered(REPO, ISSUE, 70))
        self.assertEqual(self.attach()[0], 0)
        self.assertTrue(sr.covered(REPO, ISSUE, 70))
        self.assertEqual(self.calls, 1)

    def test_confirmed_records_reforge(self):
        self.next_envelope = {"verdict": "confirmed"}
        self.xf(same="REFORGE")
        self.assertEqual(sr.invocations(sr.read(REPO, ISSUE))[-1]["verdict"], "REFORGE")

    def test_r11_attach_needs_the_verdict_word_and_call_id(self):
        self.xf()
        for body in ("## Sticky-wicket verdict (Astra): PATCH", "## Sticky-wicket verdict: REFORGE, call call-1"):
            with self.subTest(body=body):
                self.comment_body = body
                with self.assertRaises(SystemExit):
                    self.attach()
        self.assertFalse(sr.covered(REPO, ISSUE, 70))

    def test_unusable_envelopes_are_refused(self):
        cases = {"another model": {"model": "gpt-6-sol"},
                 "two assumptions": {"assumptions": [{"verdict": "refuted"}, {"verdict": "refuted"}]},
                 "kc4 uncheckable": {"verdict": "uncheckable"},
                 "r6 failed reviewer, exit 0": {"status": "process-error"},
                 "two records": {"records": 2}}
        for name, kwargs in cases.items():
            with self.subTest(name):
                receipt = sr.read(REPO, ISSUE)
                receipt.pop("refused", None)
                sr._write(REPO, ISSUE, receipt)
                self.next_envelope = kwargs
                status, message = self.xf()
                self.assertEqual(status, 2, message)
                self.assertIn("--operator-ruling", message)
                self.assertEqual(len(self.refused()), 1)
                self.assertFalse(sr.covered(REPO, ISSUE, 70))
                self.assertEqual(len(sr.invocations(sr.read(REPO, ISSUE))), 1)

    def test_r7_a_missing_or_empty_envelope_is_refused(self):
        self.next_envelope = None
        self.assertEqual(self.xf()[0], 2)
        self.assertEqual(self.refused()[-1]["status"], "no-envelope")

    def test_kc5_a_disagreement_is_emitted(self):
        self.xf(same="REFORGE")
        events = [json.loads(line) for f in (self.tmp / "tel").rglob("*.jsonl")
                  for line in f.read_text().splitlines()]
        found = [e for e in events if e["event_type"] == "sticky.disagreement"]
        self.assertEqual([(e["attrs"]["claude_verdict"], e["attrs"]["astra_verdict"]) for e in found],
                         [("REFORGE", "PATCH")])

    def test_a_first_fire_is_not_recorded_through_xf(self):
        sr.receipt_path(REPO, ISSUE).unlink()
        with self.assertRaises(SystemExit) as raised:
            self.xf()
        self.assertIn("first sticky-wicket fire", str(raised.exception))
        self.assertEqual(self.calls, 0)

    def test_r2_a_round_takes_one_call(self):
        """Decided, refused or pending: a second --xf never makes a call."""
        self.xf()
        with self.assertRaises(SystemExit):
            self.xf()
        receipt = sr.read(REPO, ISSUE)
        receipt["invocations"] = receipt["invocations"][:1]
        receipt["refused"] = [{"through": 70, "status": "unusable", "call_id": "c"}]
        sr._write(REPO, ISSUE, receipt)
        with self.assertRaises(SystemExit) as raised:
            self.xf()
        self.assertIn("--operator-ruling", str(raised.exception))
        self.assertEqual(self.calls, 1)

    def test_r4_a_second_xf_during_the_call_is_refused(self):
        """The pending entry is written under the lock before the call, so a
        concurrent --xf on the round finds it and makes no call."""
        seen = []

        def second():
            self.during_call = None
            try:
                self.xf()
            except SystemExit as exc:
                seen.append(str(exc))
        self.during_call = second
        self.assertEqual(self.xf()[0], 0)
        self.assertEqual(self.calls, 1)
        self.assertTrue(seen and "call in progress" in seen[0], seen)

    def test_r4b_a_round_taken_after_the_reads_is_rechecked_under_the_lock(self):
        """Two runs both pass the unlocked reads; the one that writes second
        finds the round taken inside the lock and makes no call."""
        def taken(*_a, **_k):
            receipt = sr.read(REPO, ISSUE)
            receipt["refused"] = [{"through": 70, "status": "pending", "nonce": "other",
                                   "recorded_at": sr._now()}]
            sr._write(REPO, ISSUE, receipt)
            return BRIEF
        with mock.patch.object(self.builder, "sticky_brief", side_effect=taken):
            with self.assertRaises(SystemExit) as raised:
                self.xf()
        self.assertIn("changed while the brief was built", str(raised.exception))
        self.assertEqual(self.calls, 0)

    def test_astra_reads_a_detached_snapshot_of_the_pr_head(self):
        """Epoch-1 sticky PATCH (D165): the call's --cwd is a detached worktree
        at the PR head made by this run, so the caller's checkout being off
        the head, dirty (tracked or untracked) or changed during the call never
        reaches the reviewer; the snapshot is removed afterwards."""
        import subprocess  # noqa: PLC0415

        def git(*argv, cwd=None):
            return subprocess.run(["git", "-c", "user.name=t", "-c", "user.email=t@t", *argv],
                                  cwd=cwd or self.repo, check=True, capture_output=True, text=True).stdout
        (self.repo / "tracked.txt").write_text("pr\n")
        git("add", "tracked.txt")
        git("commit", "-q", "-m", "pr head")
        self.head = git("rev-parse", "HEAD").strip()
        git("commit", "-q", "--allow-empty", "-m", "off the head")
        (self.repo / "tracked.txt").write_text("steered\n")
        (self.repo / "steer.txt").write_text("x")
        seen = {}

        def look():
            tree = Path(self.call_cwd)
            seen["head"] = git("rev-parse", "HEAD", cwd=tree).strip()
            seen["detached"] = subprocess.run(["git", "symbolic-ref", "-q", "HEAD"], cwd=tree,
                                              capture_output=True).returncode != 0
            seen["tracked"] = (tree / "tracked.txt").read_text()
            seen["steer"] = (tree / "steer.txt").exists()
            seen["status"] = git("status", "--porcelain", cwd=tree)
            (self.repo / "late.txt").write_text("during the call")
            seen["late"] = (tree / "late.txt").exists()
        self.during_call = look
        self.assertEqual(self.xf()[0], 0)
        self.assertNotEqual(Path(self.call_cwd).resolve(), self.repo.resolve())
        self.assertEqual(seen, {"head": self.head, "detached": True, "tracked": "pr\n", "steer": False,
                                "status": "", "late": False})
        self.assertFalse(Path(self.call_cwd).exists(), "the snapshot is removed")
        self.assertNotIn(self.call_cwd, git("worktree", "list"))

    def test_a_failed_snapshot_removal_is_cleaned_up_by_hand(self):
        """Post-verdict row 1: a `worktree remove` that fails (here, a locked
        worktree) never leaves the snapshot or its registration behind."""
        import subprocess  # noqa: PLC0415

        def lock():
            subprocess.run(["git", "worktree", "lock", self.call_cwd], cwd=self.repo, check=True,
                           capture_output=True)
        self.during_call = lock
        self.assertEqual(self.xf()[0], 0)
        self.assertFalse(Path(self.call_cwd).exists())
        listed = subprocess.run(["git", "worktree", "list", "--porcelain"], cwd=self.repo,
                                capture_output=True, text=True).stdout
        self.assertNotIn(self.call_cwd, listed)

    def test_a_round_finalized_during_the_snapshot_gets_no_call(self):
        """Post-verdict row 2: when another run finalizes the round while the
        snapshot is made, this run makes no Astra call."""
        real = sr._snapshot

        def slow(repo_dir, tree, head):
            made = real(repo_dir, tree, head)
            receipt = sr.read(REPO, ISSUE)
            for entry in receipt["refused"]:
                if entry.get("through") == 70:
                    entry["status"] = "no-envelope"
            sr._write(REPO, ISSUE, receipt)
            self.snapshot = tree
            return made
        with mock.patch.object(sr, "_snapshot", side_effect=slow):
            status, message = self.xf()
        self.assertEqual((status, self.calls), (1, 0), message)
        self.assertIn("no Astra call was run", message)
        self.assertFalse(self.snapshot.exists(), "the snapshot is still removed")

    def test_the_deadline_restarts_when_the_call_starts(self):
        """Post-verdict row 2: the call's timeout and grace lie inside the
        pending entry's deadline, however long the snapshot took."""
        real = sr._snapshot
        seen = {}

        def slow(repo_dir, tree, head):
            receipt = sr.read(REPO, ISSUE)
            for entry in receipt["refused"]:
                entry["recorded_at"] = STALE
            sr._write(REPO, ISSUE, receipt)
            return real(repo_dir, tree, head)

        def look():
            seen["running"] = sr._running(self.refused()[-1])
        self.during_call = look
        with mock.patch.object(sr, "_snapshot", side_effect=slow):
            self.assertEqual(self.xf()[0], 0)
        self.assertEqual(seen, {"running": True})

    def test_a_failed_snapshot_makes_no_call_and_refuses_the_round(self):
        self.head = "e" * 40
        self.assertEqual(self.xf()[0], 2)
        self.assertEqual(self.calls, 0)
        self.assertEqual(self.refused()[-1]["status"], "no-envelope")

    def test_an_unattached_verdict_keeps_the_round_owed(self):
        """Reforge pass-1 finding 1: until --attach, l1_post's refusal and the
        belt's real owed check (not mocked) still hold the round."""
        self.assertIsNotNone(sr.refusal(REPO, ISSUE, self.THREAD, kind="rework"))
        self.next_envelope = {"verdict": "confirmed"}
        self.xf(same="PATCH")
        self.assertIsNotNone(sr.refusal(REPO, ISSUE, self.THREAD, kind="rework"))
        self.assertEqual(belt._sticky_owes(REPO, ISSUE, self.THREAD), "sticky-wicket-xf")
        self.comment_body = "## Sticky-wicket verdict (Astra): REFORGE, call call-1"
        self.attach()
        self.assertIsNone(sr.refusal(REPO, ISSUE, self.THREAD, kind="rework"))

    def test_an_envelope_off_the_pr_head_is_refused(self):
        self.next_envelope = {"head": "f" * 40}
        self.assertEqual(self.xf()[0], 2)
        self.assertEqual(self.refused()[-1]["status"], "head-mismatch")

    def test_a_pending_round_is_live_until_its_deadline(self):
        """Epoch-1 sticky PATCH: liveness is recorded_at + XF_TIMEOUT_S +
        XF_KILL_GRACE_S, never a pid, so a killed wrapper still holds the
        round until the call's own deadline has passed."""
        now = datetime.datetime.now(datetime.timezone.utc)
        span = sr.XF_TIMEOUT_S + sr.XF_KILL_GRACE_S
        cases = {"just recorded": (now, True),
                 "inside the kill grace": (now - datetime.timedelta(seconds=span - 5), True),
                 "past the deadline": (now - datetime.timedelta(seconds=span + 5), False),
                 "naive timestamp read as UTC": (now.replace(tzinfo=None), True)}
        for name, (at, live) in cases.items():
            with self.subTest(name):
                self.assertEqual(sr._running({"recorded_at": at.isoformat()}), live)
        self.assertFalse(sr._running({"recorded_at": "garbage"}))
        receipt = sr.read(REPO, ISSUE)
        receipt["refused"] = [{"through": 70, "status": "pending", "nonce": "n1", "recorded_at": sr._now(),
                               "out": str(self.tmp / "none.jsonl"), "astra": ASTRA}]
        sr._write(REPO, ISSUE, receipt)
        with self.assertRaises(SystemExit) as raised:
            self.xf()
        self.assertIn("call in progress", str(raised.exception))
        self.assertEqual(self.calls, 0)

    def test_a_refusal_keeps_where_the_call_writes(self):
        """Reforge pass-1 finding 3: a late envelope is still shown to the operator."""
        self.next_envelope = {"verdict": "uncheckable"}
        self.xf()
        entry = self.refused()[-1]
        self.assertTrue(entry["out"].endswith("envelope.jsonl"))
        write_envelope(entry["out"], verdict="confirmed", head=self.head)
        self.comment_body = "## Sticky-wicket ruling: PATCH"
        status, message = self._operator(dry_run=True)
        self.assertIn("REFORGE", message)

    def test_history_survives_the_next_write(self):
        """Reforge pass-1 finding 4: xf_history and refused are carried."""
        receipt = sr.read(REPO, ISSUE)
        receipt["xf_history"] = [{"through": 70, "verdict": "PATCH"}]
        receipt["refused"] = [{"through": 60, "status": "unusable"}]
        entry = {"verdict": "REFORGE", "through": 70, "family": "operator",
                 "comment_url": f"https://github.com/{REPO}/issues/{ISSUE}#issuecomment-120",
                 "recorded_at": "x"}
        after = sr.with_invocation(receipt, REPO, ISSUE, entry)
        self.assertEqual(after["xf_history"], receipt["xf_history"])
        self.assertEqual(after["refused"], receipt["refused"])

    def test_attach_refuses_a_verdict_with_no_call_id(self):
        self.next_envelope = {"call": None}
        self.xf()
        with self.assertRaises(SystemExit) as raised:
            self.attach()
        self.assertIn("no call id", str(raised.exception))

    def test_a_refusal_at_the_lock_leaves_no_brief(self):
        """Reforge pass-1 finding 7: the brief is written only after the round
        is reserved."""
        def taken(*_a, **_k):
            receipt = sr.read(REPO, ISSUE)
            receipt["refused"] = [{"through": 70, "status": "pending", "nonce": "other",
                                   "recorded_at": sr._now()}]
            sr._write(REPO, ISSUE, receipt)
            return BRIEF
        with mock.patch.object(self.builder, "sticky_brief", side_effect=taken):
            with self.assertRaises(SystemExit):
                self.xf()
        self.assertEqual(list((sr.receipt_dir() / "xf").rglob("brief.md")), [])

    def test_r1_r12_a_dead_pending_is_finalized_from_its_envelope(self):
        """D161: a crash after the call leaves the pending entry and its
        envelope; the next --xf finalizes from it and never calls again."""
        out = self.tmp / "left.jsonl"
        write_envelope(out, verdict="confirmed", call="call-9")
        receipt = sr.read(REPO, ISSUE)
        receipt["refused"] = [{"through": 70, "status": "pending", "nonce": "n1", "recorded_at": STALE,
                               "out": str(out), "astra": ASTRA,
                               "same_family_verdict": "PATCH"}]
        sr._write(REPO, ISSUE, receipt)
        status, _ = self.xf()
        self.assertEqual(status, 0)
        self.assertEqual(self.calls, 0)
        self.assertEqual(sr.invocations(sr.read(REPO, ISSUE))[-1]["call_id"], "call-9")
        self.assertEqual(self.refused(), [])

    def test_a_dead_pending_with_no_envelope_is_refused(self):
        receipt = sr.read(REPO, ISSUE)
        receipt["refused"] = [{"through": 70, "status": "pending", "nonce": "n1", "recorded_at": STALE,
                               "out": str(self.tmp / "none.jsonl"), "astra": ASTRA}]
        sr._write(REPO, ISSUE, receipt)
        self.assertEqual(self.xf()[0], 2)
        self.assertEqual(self.calls, 0)

    def test_r5_finalize_never_follows_an_operator_ruling(self):
        def operator_rules():
            receipt = sr.read(REPO, ISSUE)
            entry = {"verdict": "REFORGE", "through": 70, "family": "operator",
                     "comment_url": f"https://github.com/{REPO}/issues/{ISSUE}#issuecomment-120",
                     "recorded_at": "2026-12-03T12:00:00+00:00"}
            sr._write(REPO, ISSUE, sr.with_invocation(receipt, REPO, ISSUE, entry))
        self.during_call = operator_rules
        status, _ = self.xf()
        self.assertEqual(status, 1)
        receipt = sr.read(REPO, ISSUE)
        self.assertEqual(receipt["invocations"][-1]["family"], "operator")
        self.assertEqual(receipt["xf_history"][-1]["verdict"], "PATCH")

    def test_two_spellings_of_the_slug_share_one_receipt(self):
        """Epoch-1 sticky PATCH: GitHub slugs are case-insensitive."""
        self.assertEqual(sr.receipt_path(REPO.upper(), ISSUE), sr.receipt_path(REPO, ISSUE))
        self.assertIsNotNone(sr.read(REPO.upper(), ISSUE))
        self.assertTrue(sr.receipt_path(REPO.upper(), ISSUE).name.islower())

    def test_the_brief_diffs_against_the_pr_base_commit(self):
        seen = []
        with mock.patch.object(self.builder, "sticky_brief",
                               side_effect=lambda *a, **k: seen.append(k.get("base")) or BRIEF):
            self.xf()
        self.assertEqual(seen, ["0" * 40])

    def test_a_pr_with_no_base_sha_is_refused(self):
        real = self._gh

        def no_base(path):
            got = real(path)
            if "/pulls/" in path:
                got["base"].pop("sha")
            return got
        with mock.patch.object(sr, "_gh_json", side_effect=no_base), self.assertRaises(SystemExit) as raised:
            sr.record_xf(REPO, ISSUE, 70, pr=7, repo_dir=str(self.repo), same_family="PATCH")
        self.assertIn("base SHA", str(raised.exception))
        self.assertEqual(self.calls, 0)

    def test_r9_a_brief_refusal_writes_no_pending(self):
        with mock.patch.object(self.builder, "sticky_brief", side_effect=ValueError("line 3: url")):
            with self.assertRaises(SystemExit) as raised:
                self.xf()
        self.assertIn("nothing written", str(raised.exception))
        self.assertEqual((self.calls, self.refused()), (0, []))

    def test_the_lock_is_exclusive(self):
        import fcntl  # noqa: PLC0415
        with sr.receipt_lock():
            with open(sr.receipt_dir() / ".lock", "a", encoding="utf-8") as other:
                with self.assertRaises(BlockingIOError):
                    fcntl.flock(other, fcntl.LOCK_EX | fcntl.LOCK_NB)

    def test_a_same_family_record_never_erases_astras_entry(self):
        """Pass-2 finding: reusing Astra's comment URL is refused and the
        dedup keeps an astra entry."""
        self.xf()
        self.attach()
        url = f"https://github.com/{REPO}/issues/{ISSUE}#issuecomment-99"
        receipt = sr.read(REPO, ISSUE)
        kept = sr.with_invocation(receipt, REPO, ISSUE, {"verdict": "PATCH", "through": 3, "family": "claude",
                                                         "comment_url": url, "recorded_at": "x"})
        self.assertIn("astra", [e["family"] for e in kept["invocations"]])
        with self.assertRaises(SystemExit):
            sr._refuse_reused_url(receipt, url)

    def _operator(self, dry_run=False):
        with mock.patch.object(sr, "_gh_json", side_effect=self._gh):
            return sr.record_operator(REPO, ISSUE, 70, "PATCH",
                                      "https://github.com/x#issuecomment-99", dry_run=dry_run)

    def test_kc13_the_operator_ruling_needs_a_refused_entry(self):
        with self.assertRaises(SystemExit) as raised:
            self._operator(dry_run=True)
        self.assertIn("no refused cross-family call", str(raised.exception))

    def test_kc13_the_operator_ruling_needs_the_gate_grant(self):
        self.next_envelope = {"verdict": "uncheckable"}
        self.xf()
        self.comment_body = "## Sticky-wicket ruling: PATCH"
        self.assertEqual(self._operator(dry_run=True)[0], 0)
        import _preflight  # noqa: PLC0415
        with mock.patch.object(_preflight, "require", return_value="no live precheck receipt"), \
                self.assertRaises(SystemExit):
            self._operator()
        with mock.patch.object(_preflight, "require", return_value=None):
            self.assertEqual(self._operator()[0], 0)
        receipt = sr.read(REPO, ISSUE)
        self.assertEqual(receipt["invocations"][-1]["family"], "operator")
        self.assertTrue(sr.covered(REPO, ISSUE, 70))

    def test_the_operator_never_rules_over_a_live_call(self):
        receipt = sr.read(REPO, ISSUE)
        receipt["refused"] = [{"through": 70, "status": "pending", "nonce": "n", "recorded_at": sr._now()}]
        sr._write(REPO, ISSUE, receipt)
        with self.assertRaises(SystemExit) as raised:
            self._operator(dry_run=True)
        self.assertIn("in progress", str(raised.exception))

    def test_kc8_the_belt_owes_the_cross_family_step_on_a_repeat(self):
        with mock.patch.object(belt, "_sticky_wicket_owed", return_value=True):
            self.assertEqual(belt._sticky_owes(REPO, ISSUE, []), "sticky-wicket-xf")
            sr.receipt_path(REPO, ISSUE).unlink()
            self.assertEqual(belt._sticky_owes(REPO, ISSUE, []), "sticky-wicket")

    def test_an_abbreviated_operator_flag_never_parses(self):
        """Pass-1 finding: argparse must not expand `--op` to the gated
        `--operator-ruling`, which the precheck gate matches literally. R3:
        the retired `--envelope` is rejected too."""
        import subprocess  # noqa: PLC0415
        for flag in (["--op"], ["--operator"], ["--operator-rul"], ["--envelope", "e.jsonl"]):
            with self.subTest(flag=flag):
                run = subprocess.run([sys.executable, sr.__file__, "record", *flag, "--repo", REPO,
                                      "--issue", str(ISSUE), "--through", "70", "--verdict", "PATCH",
                                      "--comment-url", "https://github.com/x#issuecomment-99"],
                                     capture_output=True, text=True)
                self.assertEqual(run.returncode, 2, run.stderr)
                self.assertIn("unrecognized arguments", run.stderr)

    def test_the_gate_classifies_the_operator_ruling_as_its_gated_mode(self):
        """The real registry and classifier, no mock."""
        sys.path.insert(0, str(Path(sr.__file__).resolve().parent.parent / "precheck"))
        import gate_receipt  # noqa: PLC0415
        tool = gate_receipt.precheck_tool(sr.TOOL_PATH)
        argv = ["record", "--operator-ruling", "--repo", REPO, "--issue", str(ISSUE), "--through", "70",
                "--verdict", "PATCH", "--comment-url", "u"]
        mode, real = gate_receipt.classify(tool, argv)
        self.assertEqual((mode["name"], real, mode["receipt_writer"]), ("record --operator-ruling", True, False))
        self.assertFalse(gate_receipt.classify(tool, argv + ["--dry-run"])[1])

    def test_the_refusal_names_record_xf(self):
        reason = sr.refusal(REPO, ISSUE, self.THREAD)
        self.assertIn("record --xf", reason)
        self.assertIn("BACKGROUND", reason)
        self.assertIn("--attach", reason)


class RunCallTests(unittest.TestCase):
    def test_the_call_runs_in_its_own_process_group(self):
        """Reforge pass-1 finding 3: a new session (process group) so a timeout
        or kill ends the whole call tree."""
        seen = {}

        class Proc:
            pid = 4242

            def wait(self, timeout=None):
                return 0

        def popen(argv, **kwargs):
            seen.update(kwargs)
            return Proc()
        with mock.patch.object(sr.subprocess, "Popen", side_effect=popen):
            sr._run_call(Path("/bin/true"), [], ASTRA)
        self.assertTrue(seen.get("start_new_session"))
        self.assertEqual(seen["env"]["CROSS_FAMILY_VERIFY_MODEL"], ASTRA)

    def test_a_call_that_ignores_term_is_killed_after_the_grace(self):
        """Timeout: SIGTERM to the group, then SIGKILL once the kill grace has
        passed, so _run_call never returns while the call can still write."""
        with tempfile.TemporaryDirectory() as tmp:
            stub = Path(tmp) / "stub.sh"
            marker = Path(tmp) / "alive"
            # Bounded (about 6 s) so a mutant that never sends SIGKILL
            # cannot leave the stub running after the test.
            stub.write_text(f"#!/bin/sh\ntrap '' TERM\ni=0\nwhile [ $i -lt 60 ]; do touch {marker}; "
                            "sleep 0.1; i=$((i+1)); done\n")
            stub.chmod(0o755)
            sent = []
            real = os.killpg

            def killpg(pid, sig):
                sent.append(sig)
                real(pid, sig)
            with mock.patch.object(sr, "XF_TIMEOUT_S", 1), mock.patch.object(sr, "XF_KILL_GRACE_S", 1), \
                    mock.patch.object(sr.os, "killpg", side_effect=killpg):
                sr._run_call(stub, [], ASTRA)
            self.assertEqual(sent, [signal.SIGTERM, signal.SIGKILL])
            marker.unlink(missing_ok=True)
            time.sleep(0.3)
            self.assertFalse(marker.exists(), "the call tree is dead when _run_call returns")

    def test_a_descendant_ignoring_term_dies_when_its_leader_exits(self):
        """Post-verdict row 5: the leader exits on SIGTERM, but a descendant
        in its group ignores it; the group is still killed after the grace."""
        with tempfile.TemporaryDirectory() as tmp:
            stub = Path(tmp) / "stub.sh"
            marker = Path(tmp) / "alive"
            stub.write_text("#!/bin/bash\n"
                            f"( trap '' TERM; i=0; while [ $i -lt 60 ]; do touch {marker}; sleep 0.1; "
                            "i=$((i+1)); done ) &\n"
                            "trap 'exit 0' TERM\nwhile :; do sleep 0.1; done\n")
            stub.chmod(0o755)
            with mock.patch.object(sr, "XF_TIMEOUT_S", 1), mock.patch.object(sr, "XF_KILL_GRACE_S", 1):
                sr._run_call(stub, [], ASTRA)
            marker.unlink(missing_ok=True)
            time.sleep(0.4)
            self.assertFalse(marker.exists(), "a descendant outlived _run_call")


if __name__ == "__main__":
    unittest.main()
