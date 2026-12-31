"""The review's decline ledger (harmonic-forge#1789)."""
from __future__ import annotations

import contextlib
import io
import json
import sys
import tempfile
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
import cuts
import ledger
import measure

FORGE, HRSE = "vitalharmony/harmonic-forge", "vitalharmony/hrse"
RULE = "rule:R-0001"


def review_folder(root: Path, name: str, day: int, rows: list[dict], repo: str = FORGE) -> Path:
    """A machine ledger, written as `review.py` writes one."""
    folder = root / name
    folder.mkdir()
    entry = {"repo": repo, "sha": "a" * 40, "measured_sha": "a" * 40, "tag": "v0.1.0", "from": "b" * 40,
             "boundary_kind": "tag", "review_date": f"2026-12-{day:02}T12:00:00+00:00", "previous": None}
    (folder / ledger.LEDGER).write_text(json.dumps({"schema": 1, "repos": [entry], "rows": rows}), encoding="utf-8")
    return folder


class Case(unittest.TestCase):
    def setUp(self) -> None:
        top = tempfile.TemporaryDirectory()
        self.addCleanup(top.cleanup)
        self.root = Path(top.name).resolve()
        self.old = review_folder(self.root, "forge-v0.1.0", 1, [measure.row("rule", "R-0001", FORGE, {})])
        self.new = review_folder(self.root, "forge-v0.2.0", 2, [
            measure.row("rule", "R-0001", FORGE, {"unavailable": ledger.KEPT}),
            measure.row("state", "belt", "host", {"files": 1})])

    def call(self, *args: str, folder: Path | None = None) -> tuple[int, str]:
        shown = io.StringIO()
        with contextlib.redirect_stdout(shown), contextlib.redirect_stderr(shown):
            code = cuts.main([args[0], "--folder", str(folder or self.new), *args[1:]])
        return code, shown.getvalue()

    def propose(self, command: str, verdict: str = "fix", signal: str = "10", change: str = "shorten it",
                folder: Path | None = None) -> int:
        return self.call(command, "--id", RULE, "--repo", FORGE, "--verdict", verdict, "--change", change,
                         "--signal", signal, folder=folder)[0]

    def entry(self) -> dict | None:
        return cuts.find(cuts.load(self.new), RULE, FORGE)


class DeclineTests(Case):
    def test_a_declined_fix_comes_back_at_double_its_signal_or_as_another_verdict(self) -> None:
        self.assertEqual(self.propose("decline"), 0)
        for verdict, signal, admitted in (("fix", 10, False), ("fix", 19, False), ("fix", 20, True),
                                          ("retire", 10, True), ("fix", None, False)):
            with self.subTest(verdict=verdict, signal=signal):
                self.assertIs(cuts.admits(self.entry(), verdict, signal), admitted)
        self.assertTrue(cuts.admits(None, "fix", None))

    def test_a_signal_of_zero_is_doubled_by_any_number_above_it(self) -> None:
        self.propose("decline", signal="0")
        self.assertFalse(cuts.admits(self.entry(), "fix", 0))
        self.assertTrue(cuts.admits(self.entry(), "fix", 1))

    def test_a_reworded_second_decline_is_permanent_until_the_operator_reopens_it(self) -> None:
        self.propose("decline")
        self.propose("decline", verdict="retire", change="other words")
        self.assertEqual((self.entry()["times"], self.entry()["permanent"]), (2, True))
        for verdict in ("fix", "retire", "keep"):
            self.assertFalse(cuts.admits(self.entry(), verdict, 100))
        self.assertEqual(self.call("reopen", "--id", RULE, "--repo", FORGE)[0], 0)
        self.assertTrue(cuts.admits(self.entry(), "fix", 10))
        self.assertEqual(self.call("reopen", "--id", "rule:R-9", "--repo", FORGE)[0], 2)

    def test_a_lapse_is_no_decline_and_does_not_undo_one(self) -> None:
        self.propose("lapse")
        self.assertEqual((self.entry()["times"], self.entry()["reason"]), (0, cuts.NO_REASON))
        self.assertTrue(cuts.admits(self.entry(), "fix", 10))
        self.propose("decline")
        self.propose("lapse")
        self.assertEqual((self.entry()["times"], self.entry()["permanent"]), (1, False))
        self.propose("decline")
        self.propose("lapse")
        self.assertFalse(cuts.admits(self.entry(), "fix", 100))

    def test_one_target_in_two_repos_is_two_entries(self) -> None:
        self.propose("decline")
        self.call("decline", "--id", RULE, "--repo", HRSE, "--verdict", "fix", "--change", "x")
        self.assertEqual([entry["times"] for entry in cuts.load(self.new)], [1, 1])

    def test_the_notes_say_what_is_not_done_and_why(self) -> None:
        self.call("decline", "--id", RULE, "--repo", FORGE, "--verdict", "fix", "--change", "two\nlines",
                  "--reason", "it pays for itself", "--revisit", "after 1.0")
        notes = (self.new / cuts.NOTES).read_text(encoding="utf-8")
        for text in (RULE, "fix, two lines", "Why: it pays for itself", "Revisit when: after 1.0"):
            self.assertIn(text, notes)
        self.assertEqual(sorted(p.name for p in self.new.iterdir()), ["cuts.json", "cuts.md", "ledger.json"])

    def test_bad_arguments_and_a_bad_file_are_refused(self) -> None:
        for change in (("--id", "R-0001"), ("--repo", "forge"), ("--verdict", "cut"), ("--signal", "nan")):
            args = {"--id": RULE, "--repo": FORGE, "--verdict": "fix", "--change": "x", **dict([change])}
            with self.subTest(change):
                try:
                    code = self.call("decline", *(part for pair in args.items() for part in pair))[0]
                except SystemExit as exc:  # argparse's own refusal
                    code = exc.code
                self.assertEqual((code, cuts.load(self.new)), (2, []))
        self.propose("decline")
        good = json.loads((self.new / cuts.CUTS).read_text(encoding="utf-8"))
        for entries in ([{**good["entries"][0], "permanent": 1}], good["entries"] * 2, [{"id": RULE}]):
            (self.new / cuts.CUTS).write_text(json.dumps({"schema": 1, "entries": entries}), encoding="utf-8")
            with self.assertRaises(ledger.LedgerError):
                cuts.load(self.new)
        (self.new / cuts.CUTS).write_text("{", encoding="utf-8")
        self.assertEqual(self.propose("decline"), 2)


class NewestTests(Case):
    def test_every_command_refuses_an_older_folder(self) -> None:
        before = (self.old / ledger.LEDGER).read_bytes()
        self.assertEqual([self.propose("decline", folder=self.old), self.propose("lapse", folder=self.old),
                          self.call("reopen", "--id", RULE, "--repo", FORGE, folder=self.old)[0],
                          self.call("settle", "--id", RULE, "--verdict", "fix", "--status", "closed",
                                    folder=self.old)[0]], [2, 2, 2, 2])
        self.assertEqual([p.name for p in self.old.iterdir()], ["ledger.json"])
        self.assertEqual((self.old / ledger.LEDGER).read_bytes(), before)

    def test_the_refusal_names_the_newest_folder(self) -> None:
        self.assertIn("use forge-v0.2.0", self.call("reopen", "--id", RULE, "--repo", FORGE, folder=self.old)[1])

    def test_settle_reads_each_repos_own_newest_ledger(self) -> None:
        other = review_folder(self.root, "hrse-v3.0.0", 3, [measure.row("state", "belt", "host", {})], HRSE)
        settle = ("--verdict", "keep", "--status", "open")
        self.assertEqual(self.call("settle", "--id", RULE, *settle)[0], 0)  # the newest that covers forge
        self.assertEqual(self.call("settle", "--id", "state:belt", *settle)[0], 2)
        self.assertEqual(self.call("settle", "--id", "state:belt", *settle, folder=other)[0], 0)
        self.assertEqual(self.propose("decline"), 2)
        self.assertEqual(self.propose("decline", folder=other), 0)


class SettleTests(Case):
    def test_a_kept_row_is_closed_and_the_next_review_does_not_carry_it(self) -> None:
        def carried() -> list[str]:
            rows: list[dict] = []
            ledger.carry(rows, json.loads((self.new / ledger.LEDGER).read_text(encoding="utf-8"))["rows"])
            return [row["id"] for row in rows]

        self.assertEqual(self.call("settle", "--id", RULE, "--verdict", "fix", "--status", "open")[0], 0)
        self.assertEqual(carried(), [RULE])
        self.assertEqual(self.call("settle", "--id", RULE, "--verdict", "fix", "--status", "closed")[0], 0)
        self.assertEqual(carried(), [])
        self.assertEqual(self.call("settle", "--id", "rule:R-9", "--verdict", "fix", "--status", "open")[0], 2)

    def test_a_by_hand_ledger_is_refused(self) -> None:
        hand = self.root / "hand"
        hand.mkdir()
        (hand / ledger.LEDGER).write_text(json.dumps({"repo": FORGE, "sha": "c", "review_date": "2027-01-01"}))
        self.assertEqual(self.call("settle", "--id", RULE, "--verdict", "fix", "--status", "open", folder=hand)[0], 2)


if __name__ == "__main__":
    unittest.main()
