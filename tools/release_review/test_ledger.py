"""The release review's ledger and diff (harmonic-forge#1788)."""
from __future__ import annotations

import copy
import sys
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
import ledger

REPO = "vitalharmony/harmonic-forge"
OPEN = {"verdict": "cut", "status": "open", "date": "2026-12-01"}
CLOSED = {**OPEN, "status": "closed"}
NONE = {"rose": [], "quiet": []}


def row(name: str, kind: str = "area", decision: dict | None = None, **measurements: object) -> dict:
    return {"id": f"{kind}:{name}", "repo": REPO, "kind": kind, "measurements": measurements,
            "last_decision": decision}


def whole(*rows: dict) -> dict:
    return {"schema": 1, "rows": list(rows), "repos": [{
        "repo": REPO, "sha": "a" * 40, "measured_sha": "a" * 40, "tag": "v0.4.0", "from": "b" * 40,
        "boundary_kind": "tag", "review_date": "2026-12-01T08:00:00+00:00", "previous": None}]}


class CheckTests(unittest.TestCase):
    def test_a_good_ledger_passes(self):
        ledger.check(whole(row("a", lines=1, names=["x"], other={"unavailable": "why"}), row("b", decision=OPEN)))

    def test_a_missing_field_a_wrong_type_an_unknown_key_and_a_repeated_id_are_refused(self):
        good = whole(row("a"))
        cases = {"no 'kind'": lambda l: l["rows"][0].pop("kind"),
                 "no 'boundary_kind'": lambda l: l["repos"][0].pop("boundary_kind"),
                 "is empty": lambda l: l["repos"].clear(),
                 "must be integer": lambda l: l.update(schema=True),
                 "unknown key": lambda l: l["rows"][0].update(extra=1),
                 "must be one of": lambda l: l["repos"][0].update(boundary_kind="guess"),
                 "invalid value": lambda l: l["repos"][0].update(sha="short"),
                 "must be object or null": lambda l: l["rows"][0].update(last_decision="open"),
                 "given twice": lambda l: l["rows"].append(row("a"))}
        for message, spoil in cases.items():
            bad = copy.deepcopy(good)
            spoil(bad)
            with self.subTest(message), self.assertRaisesRegex(ledger.LedgerError, message):
                ledger.check(bad)


class DiffTests(unittest.TestCase):
    def test_the_first_four_lists(self):
        before = [row("kept", lines=9), row("gone"), row("at", lines=10), row("over", lines=11), row("text", lines="9")]
        after = [row("kept", lines=11, decision=OPEN), row("came", lines=99, decision=CLOSED),
                 row("at", lines=11), row("over", lines=12), row("text", lines=11)]
        self.assertEqual(ledger.diff_rows(after, before, {"area.lines": 10, "state.lines": 1}), {
            "new": ["area:came"], "removed": ["area:gone"], "open": ["area:kept"], **NONE,
            "crossed": [{"id": "area:at", "measurement": "lines", "previous": 10, "current": 11, "limit": 10},
                        {"id": "area:kept", "measurement": "lines", "previous": 9, "current": 11, "limit": 10}]})

    def test_only_a_code_number_that_rose_is_in_rose(self):
        why = {"unavailable": "why"}
        rows = [row("up", "code", count=5, change=2, rises_in_a_row=2, files=["a.py"]),
                row("same", "code", count=5, change=0, rises_in_a_row=0), row("down", "code", count=5, change=-1),
                row("first", "code", count=5, change=why, rises_in_a_row=1), row("area", lines=5, change=2)]
        self.assertEqual(ledger.diff_rows(rows, [], {})["rose"], [
            {"id": "code:up", "count": 5, "change": 2, "rises_in_a_row": 2, "files": ["a.py"]}])
        self.assertNotIn("rose", ledger.diff_rows(rows, None, {}))

    def test_a_check_is_quiet_after_three_releases_while_it_can_still_be_counted(self):
        rows = [row("three", "check", caught=0, quiet_releases=3), row("two", "check", caught=0, quiet_releases=2),
                row("dropped", "check", caught={"unavailable": "why"}, quiet_releases=3),
                row("kept", "check", unavailable=ledger.KEPT), row("four", "check", caught=0, quiet_releases=4)]
        self.assertEqual(ledger.diff_rows(rows, [], {})["quiet"], ["check:four", "check:three"])

    def test_with_no_earlier_machine_ledger_it_is_a_baseline(self):
        self.assertEqual(sorted(ledger.diff_rows([row("a")], None, {})), ["baseline", "reason"])
        by_hand = ledger.Past("forge-v0.4.0", [{"repo": REPO}], None)
        self.assertIsNone(ledger.rows_of(by_hand, REPO))

    def test_a_kind_unavailable_on_either_side_is_in_no_list(self):
        absent = row(REPO, "rule", unavailable="no registry")
        rules = [row("R-0001", "rule", fires=1), row("R-0002", "rule", fires=1)]
        for before, after in ((rules, [absent]), ([absent], rules)):
            found = ledger.diff_rows(after, before, {"rule.fires": 0})
            self.assertEqual((found["new"], found["removed"], found["crossed"]), ([], [], []))

    def test_decisions_survive_two_unavailable_runs(self):
        first = [row("R-0001", "rule", decision=OPEN), row("R-0002", "rule")]
        second, third = ([row(REPO, "rule", unavailable="gone")] for _ in range(2))
        ledger.carry(second, first)
        ledger.carry(third, second)
        self.assertEqual(ledger.diff_rows(third, second, {})["open"], ["rule:R-0001"])
        last = [row("R-0001", "rule"), row("R-0002", "rule")]
        ledger.carry(last, third)
        self.assertEqual([one["last_decision"] for one in last], [OPEN, None])

    def run_after(self, previous: list[dict], *rows: dict) -> tuple[list[dict], dict]:
        """One run's rows, with the decisions it carries, and its diff."""
        now = list(rows)
        ledger.carry(now, previous)
        ledger.check(whole(*now))
        return now, ledger.diff_rows(now, previous, {"rule.fires": 0})

    def test_an_open_decision_outlives_its_row_until_it_is_closed(self):
        other = row("R-0002", "rule")
        kept, found = self.run_after([row("R-0001", "rule", decision=OPEN, fires=0), other], other)
        self.assertEqual((found["removed"], found["open"]), (["rule:R-0001"], ["rule:R-0001"]))
        for _ in range(2):  # removed once, and open for as long as it is
            kept, found = self.run_after(kept, other)
            self.assertEqual(found, {"new": [], "removed": [], "crossed": [], "open": ["rule:R-0001"], **NONE})
        back, found = self.run_after(kept, other, row("R-0001", "rule", fires=5))
        self.assertEqual((found["new"], found["crossed"], found["open"]), (["rule:R-0001"], [], ["rule:R-0001"]))
        self.assertEqual((len(back), back[1]["last_decision"]), (2, OPEN))
        next(one for one in kept if one["id"] == "rule:R-0001")["last_decision"] = CLOSED
        kept, found = self.run_after(kept, other)
        self.assertEqual((len(kept), found), (1, {"new": [], "removed": [], "crossed": [], "open": [], **NONE}))

    def test_a_kind_that_was_unavailable_keeps_every_decision_and_hides_no_later_change(self):
        absent = row(REPO, "rule", unavailable="no registry")
        kept = [row("R-0001", "rule", decision=OPEN), row("R-0002", "rule", decision=CLOSED), row("R-0003", "rule")]
        for _ in range(2):
            kept, found = self.run_after(kept, dict(absent))
            self.assertEqual(found, {"new": [], "removed": [], "crossed": [], "open": ["rule:R-0001"], **NONE})
        kept, found = self.run_after(kept, row("R-0002", "rule"))
        self.assertEqual([(one["id"], one["last_decision"]) for one in kept],
                         [("rule:R-0002", CLOSED), ("rule:R-0001", OPEN)])
        self.assertEqual((found["removed"], found["open"]), ([], ["rule:R-0001"]))

    def test_a_decision_on_a_whole_kind_does_not_hide_that_kind_once_it_reads_again(self):
        absent = row(REPO, "rule", decision=OPEN, unavailable="no registry")
        kept, found = self.run_after([absent], row("R-0001", "rule", fires=0))
        self.assertEqual(found["open"], [f"rule:{REPO}"])
        kept, found = self.run_after(kept, row("R-0001", "rule", fires=1), row("R-0002", "rule"))
        self.assertEqual((found["new"], [one["id"] for one in found["crossed"]]), (["rule:R-0002"], ["rule:R-0001"]))


if __name__ == "__main__":
    unittest.main()
