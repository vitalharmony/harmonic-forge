"""The release review's ledger and diff (harmonic-forge#1788)."""
from __future__ import annotations

import copy
import sys
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
import ledger  # noqa: E402

REPO = "vitalharmony/harmonic-forge"
OPEN = {"verdict": "cut", "status": "open", "date": "2026-12-01"}
CLOSED = {**OPEN, "status": "closed"}


def row(name: str, kind: str = "area", decision: dict | None = None, **measurements: object) -> dict:
    return {"id": f"{kind}:{name}", "repo": REPO, "kind": kind, "measurements": measurements,
            "last_decision": decision}


def whole(*rows: dict) -> dict:
    return {"schema": 1, "rows": list(rows), "repos": [{
        "repo": REPO, "sha": "a" * 40, "measured_sha": "a" * 40, "tag": "v0.4.0", "from": "b" * 40,
        "boundary_kind": "tag", "review_date": "2026-12-01", "previous": None}]}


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
    def test_the_four_lists(self):
        before = [row("kept", lines=9), row("gone"), row("at", lines=10), row("over", lines=11), row("text", lines="9")]
        after = [row("kept", lines=11, decision=OPEN), row("came", lines=99, decision=CLOSED),
                 row("at", lines=11), row("over", lines=12), row("text", lines=11)]
        self.assertEqual(ledger.diff_rows(after, before, {"area.lines": 10, "state.lines": 1}), {
            "new": ["area:came"], "removed": ["area:gone"], "open": ["area:kept"],
            "crossed": [{"id": "area:at", "measurement": "lines", "previous": 10, "current": 11, "limit": 10},
                        {"id": "area:kept", "measurement": "lines", "previous": 9, "current": 11, "limit": 10}]})

    def test_with_no_limits_crossed_is_unavailable(self):
        self.assertEqual(ledger.diff_rows([], [], None)["crossed"], ledger.NO_THRESHOLDS)

    def test_with_no_earlier_machine_ledger_it_is_a_baseline(self):
        self.assertEqual(sorted(ledger.diff_rows([row("a")], None, None)), ["baseline", "reason"])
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
        self.assertEqual(ledger.diff_rows(third, second, None)["open"], ["rule:R-0001"])
        last = [row("R-0001", "rule"), row("R-0002", "rule")]
        ledger.carry(last, third)
        self.assertEqual([one["last_decision"] for one in last], [OPEN, None])


if __name__ == "__main__":
    unittest.main()
