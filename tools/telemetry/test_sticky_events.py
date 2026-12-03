#!/usr/bin/env python3
"""Tests for the sticky-wicket thread pass (harmonic-forge#1735 AC2, AC4)."""
from __future__ import annotations

import json
import sys
import unittest
from pathlib import Path

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE))

import sticky_events as se  # noqa: E402

WHERE = {"account": "vitalharmony", "org": "vitalharmony", "repo": "vitalharmony/hrse", "issue": 7}


def _at(cid: int) -> str:
    return f"2026-11-{1 + cid // 24:02d}T{cid % 24:02d}:00:00Z"


def c(cid: int, body: str) -> dict:
    return {"id": cid, "body": body, "created_at": _at(cid), "updated_at": _at(cid)}


def gate(cid: int, verdict: str = "FAIL", sha: str = "abc1234def") -> dict:
    return c(cid, f"## Lane 3 Gate Results — {verdict}\n\n**Verdict:** {verdict}\nHead-SHA: `{sha}`\n\n"
                  "<!-- l1-post v1; kind=gate-result; posted-by=LANE3 -->")


def rework(cid: int, kind: str = "correction") -> dict:
    return c(cid, f"## Rework\n\n**Finding:** x\n\n<!-- l1-post v1; kind=rework; rework={kind}; sha=a -->")


def verdict(cid: int, word: str = "PATCH") -> dict:
    return c(cid, f"## Sticky-wicket verdict: {word}\n\nnarrow fix")


def of(events: list[dict], kind: str) -> list[dict]:
    return [e for e in events if e["event_type"] == kind]


def run(comments: list[dict], receipt: dict | None = None) -> list[dict]:
    return se.thread_events(comments, receipt=receipt, **WHERE)


class RoundTests(unittest.TestCase):
    def test_rounds_are_sticky_receipts_count(self):
        """Kill check 2: a relay rework and a rework answering its FAIL are no
        rounds, so four comments are two rounds. A counter that counts every
        rework says four."""
        events = run([gate(1), rework(2), rework(3, "relay"), gate(4)])
        self.assertEqual([e["attrs"]["comment_id"] for e in of(events, "sticky.round")], ["1", "4"])
        self.assertEqual({e["attrs"]["round_kind"] for e in of(events, "sticky.round")}, {"gate"})

    def test_a_counted_rework_is_a_rework_round(self):
        rounds = of(run([gate(1, "PASS"), rework(2)]), "sticky.round")
        self.assertEqual([(e["attrs"]["comment_id"], e["attrs"]["round_kind"], e["attrs"]["is_pass"])
                          for e in rounds], [("1", "gate", True), ("2", "rework", False)])


class VerdictDetectionTests(unittest.TestCase):
    def test_every_verdict_is_numbered_not_only_the_newest(self):
        """Kill check 3: H2674 drew PATCH twice."""
        events = run([gate(1), gate(2), verdict(3), gate(4), gate(5), verdict(6)])
        self.assertEqual([e["attrs"]["invocation_n"] for e in of(events, "sticky.verdict")], [1, 2])
        self.assertEqual([e["attrs"]["invocation_n"] for e in of(events, "sticky.invoked")], [1, 2])

    def test_a_quoted_section_is_not_a_verdict(self):
        """Kill check 8: only the first non-blank line is read, after quotes
        and fences are gone."""
        later = c(4, "## Note\n\n### Sticky-wicket\n\n**Verdict:** PATCH\n\nas above")
        quoted = c(5, "> ## Sticky-wicket verdict: PATCH\n\n## Note\n\n**Verdict:** PATCH, quoting it")
        self.assertEqual(of(run([gate(1), gate(2), verdict(3), later, quoted]), "sticky.verdict")[0]
                         ["attrs"]["comment_id"], "3")
        self.assertEqual(len(of(run([gate(1), gate(2), verdict(3), later, quoted]), "sticky.verdict")), 1)

    def test_a_heading_that_leads_with_other_text_is_a_verdict(self):
        """Case 12: H2535's form."""
        body = c(3, "## Lane 1 — H2535: sticky-wicket PATCH (narrow)\n\nbody")
        self.assertEqual(of(run([gate(1), gate(2), body]), "sticky.verdict")[0]["attrs"]["verdict"], "PATCH")

    def test_a_rework_heading_naming_the_patch_is_not_a_verdict(self):
        """Case 14: F1305 comment 8."""
        body = c(3, "## Rework — F1305: apply the sticky-wicket PATCH\n\n"
                    "<!-- l1-post v1; kind=rework; rework=correction; sha=a -->")
        self.assertEqual(of(run([gate(1), gate(2), body]), "sticky.verdict"), [])

    def test_the_word_from_a_finding_lead_line(self):
        """Case 15: F1307 comment 9."""
        body = c(3, "## Sticky-wicket\n\n**Finding:** PATCH -- the approach holds")
        self.assertEqual(of(run([gate(1), gate(2), body]), "sticky.verdict")[0]["attrs"]["verdict"], "PATCH")

    def test_a_bare_verdict_line(self):
        body = c(3, "## Sticky-wicket review\n\nVerdict: reforge")
        self.assertEqual(of(run([gate(1), gate(2), body]), "sticky.verdict")[0]["attrs"]["verdict"],
                         "REFORGE")

    def test_a_first_line_heading_with_no_word_is_an_unstated_verdict(self):
        """Rule 1 alone makes a verdict (H2324 comment 6591937306); it still
        ends its epoch."""
        found = of(run([gate(1), c(2, "## Sticky-wicket verdict — H2324\n\n**Finding:** Not thrashing."),
                        gate(3), gate(4), verdict(5)]), "sticky.verdict")
        self.assertEqual([(e["attrs"]["verdict"], e["attrs"]["round_count_at_invocation"]) for e in found],
                         [("UNSTATED", 1), ("PATCH", 2)])

    def test_a_rule_2_heading_needs_its_word(self):
        self.assertEqual(of(run([gate(1), c(2, "## Lane 1 — sticky-wicket notes\n\nthinking")]),
                            "sticky.verdict"), [])

    def test_a_verdict_bolded_with_its_word(self):
        """H2819: `**Verdict: PATCH.**`."""
        body = c(3, "## Sticky-wicket verdict — H2819\n\n**Verdict: PATCH.** The rounds are unrelated.")
        self.assertEqual(of(run([gate(1), gate(2), body]), "sticky.verdict")[0]["attrs"]["verdict"], "PATCH")

    def test_a_receipt_comment_url_is_a_verdict(self):
        """Rule 3: a verdict whose heading the rules miss is found through
        the receipt and says so."""
        odd = c(3, "## Lane 1 decision\n\nWe patch it.")
        receipt = {"invocations": [{"verdict": "PATCH", "through": 2,
                                    "comment_url": "https://github.com/o/r/issues/7#issuecomment-3"}]}
        found = of(run([gate(1), gate(2), odd], receipt), "sticky.verdict")
        self.assertEqual([(e["attrs"]["verdict"], e["attrs"]["detected_by"]) for e in found],
                         [("PATCH", "receipt")])

    def test_the_family_comes_from_the_receipt(self):
        """Post-verdict finding (amended AC3): the receipt entry's family is
        the verdict's family; a verdict with no receipt entry reads claude."""
        receipt = {"invocations": [{"verdict": "PATCH", "through": 2, "family": "astra",
                                    "comment_url": "https://github.com/o/r/issues/7#issuecomment-3"}]}
        found = of(run([gate(1), gate(2), verdict(3), gate(4), gate(5), verdict(6)], receipt),
                   "sticky.verdict")
        self.assertEqual([e["attrs"]["family"] for e in found], ["astra", "claude"])

    def test_a_legacy_receipt_with_no_history_is_one_entry(self):
        odd = c(3, "## Lane 1 decision\n\nWe patch it.")
        receipt = {"verdict": "PATCH", "through": 2,
                   "comment_url": "https://github.com/o/r/issues/7#issuecomment-3"}
        self.assertEqual(len(of(run([gate(1), gate(2), odd], receipt), "sticky.verdict")), 1)


class EpochTests(unittest.TestCase):
    def test_the_second_epoch_counts_from_the_first_verdicts_derived_through(self):
        """Case 13: the open tail at the second verdict is 2, not 4."""
        events = run([gate(1), gate(2), verdict(3), gate(4), gate(5), verdict(6)])
        tails = [e["attrs"]["round_count_at_invocation"] for e in of(events, "sticky.verdict")]
        self.assertEqual(tails, [2, 2])
        self.assertEqual(of(events, "sticky.verdict")[0]["attrs"]["through"], "2")
        self.assertEqual(of(events, "sticky.verdict")[0]["attrs"]["through_source"], "derived")

    def test_a_recorded_through_wins_and_the_difference_is_named(self):
        receipt = {"invocations": [{"verdict": "PATCH", "through": 1,
                                    "comment_url": "https://github.com/o/r/issues/7#issuecomment-3"}]}
        first = of(run([gate(1), gate(2), verdict(3)], receipt), "sticky.verdict")[0]["attrs"]
        self.assertEqual((first["through"], first["through_source"], first["derived_through"]),
                         ("1", "receipt", "2"))

    def test_due_once_per_epoch(self):
        """Kill check 9: four FAILs with no verdict owe the breaker at round 2,
        3 and 4; one sticky.due, at round 2."""
        due = of(run([gate(1), gate(2), gate(3), gate(4)]), "sticky.due")
        self.assertEqual([(e["attrs"]["comment_id"], e["attrs"]["owing_comment_id"],
                           e["attrs"]["invocation_n"]) for e in due], [("2", "2", 1)])

    def test_due_per_epoch_resets_at_the_verdict(self):
        due = of(run([gate(1), gate(2), verdict(3), gate(4), gate(5), gate(6)]), "sticky.due")
        self.assertEqual([(e["attrs"]["comment_id"], e["attrs"]["invocation_n"]) for e in due],
                         [("2", 1), ("5", 2)])

    def test_a_pass_resets_the_count(self):
        self.assertEqual(of(run([gate(1), gate(2, "PASS"), gate(3)]), "sticky.due"), [])

    def test_a_verdict_with_no_due_in_the_thread_is_unmeasured(self):
        """A breaker due only through an l1_post refusal: one FAIL, then the
        verdict. No sticky.due; the verdict is still counted."""
        events = run([gate(1), verdict(2)])
        self.assertEqual(of(events, "sticky.due"), [])
        self.assertEqual(len(of(events, "sticky.verdict")), 1)


class PayloadTests(unittest.TestCase):
    def test_no_body_reaches_an_event(self):
        """AC4."""
        events = run([gate(1), gate(2), verdict(3)])
        dumped = json.dumps(events)
        self.assertNotIn("narrow fix", dumped)
        self.assertNotIn("Gate Results", dumped)

    def test_events_pass_the_schema(self):
        import emit  # noqa: PLC0415

        for event in run([gate(1), rework(2), gate(3), gate(4), verdict(5), gate(6), gate(7)]):
            emit.prepare(dict(event))

    def test_a_body_excerpt_in_attrs_is_refused(self):
        """Kill check 6: the existing guard, as a regression."""
        import emit  # noqa: PLC0415

        event = run([gate(1), gate(2), verdict(3)])[-1]
        event["attrs"]["excerpt"] = "narrow fix"
        with self.assertRaises(emit.SchemaError):
            emit.prepare(event)

    def test_subject_ids_carry_the_extractor_version_and_are_unique(self):
        import eras  # noqa: PLC0415

        events = run([gate(1), gate(2), verdict(3), gate(4), gate(5), verdict(6)])
        ids = [(e["subject_id"], e["event_type"]) for e in events]
        self.assertEqual(len(ids), len(set(ids)))
        self.assertTrue(all(eras.EXTRACTOR_VERSION in s for s, _ in ids))


if __name__ == "__main__":
    unittest.main()
