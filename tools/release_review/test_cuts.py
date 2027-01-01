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
        return cuts.find(cuts.load(self.root), RULE, FORGE)


class DeclineTests(Case):
    def test_a_declined_fix_comes_back_at_double_its_signal_or_as_another_verdict(self) -> None:
        self.assertEqual(self.propose("decline"), 0)
        for verdict, signal, admitted in (("fix", 10, False), ("fix", 19, False), ("fix", 20, True),
                                          ("retire", 10, True), ("fix", None, False)):
            with self.subTest(verdict=verdict, signal=signal):
                self.assertIs(cuts.admits(self.entry(), verdict, signal), admitted)
        self.assertTrue(cuts.admits(None, "fix", None))

    def later(self) -> None:
        """The next review."""
        self.new = review_folder(self.root, "forge-v0.3.0", 3, [measure.row("rule", "R-0001", FORGE, {})])

    def test_a_signal_of_zero_is_doubled_by_any_number_above_it(self) -> None:
        self.propose("decline", signal="0")
        self.assertFalse(cuts.admits(self.entry(), "fix", 0))
        self.assertTrue(cuts.admits(self.entry(), "fix", 1))

    def test_a_reworded_second_decline_is_permanent_until_the_operator_reopens_it(self) -> None:
        self.propose("decline")
        self.later()
        self.propose("decline", change="other words")
        self.assertEqual((self.entry()["times"], self.entry()["permanent"]), (2, True))
        for verdict in ("fix", "retire", "keep"):
            self.assertFalse(cuts.admits(self.entry(), verdict, 100))
        self.assertEqual(self.call("reopen", "--id", RULE, "--repo", FORGE)[0], 0)
        self.assertEqual((self.entry()["times"], self.entry()["permanent"]), (0, False))
        self.assertTrue(cuts.admits(self.entry(), "fix", 10))  # the verdict it holds
        self.assertEqual(self.call("reopen", "--id", "rule:R-9", "--repo", FORGE)[0], 2)

    def test_the_same_answer_given_twice_in_one_review_is_one_decline(self) -> None:
        self.propose("decline")
        self.call("decline", "--id", RULE, "--repo", FORGE, "--verdict", "fix", "--change", "x", "--signal", "12",
                  "--reason", "it pays for itself")
        self.assertEqual([self.entry()[key] for key in ("times", "permanent", "reason", "signal")],
                         [1, False, "it pays for itself", 12])
        self.call("decline", "--id", RULE, "--repo", FORGE, "--verdict", "fix", "--change", "y")
        self.assertEqual([self.entry()[key] for key in ("times", "change", "reason", "signal")],
                         [1, "y", "it pays for itself", 12])  # what is left out keeps its value
        self.propose("decline", verdict="retire")  # another verdict is another answer
        self.assertTrue(self.entry()["permanent"])

    def test_a_lapse_is_no_decline_and_does_not_undo_one(self) -> None:
        self.propose("lapse")
        self.assertEqual((self.entry()["times"], self.entry()["reason"]), (0, cuts.NO_REASON))
        self.assertTrue(cuts.admits(self.entry(), "fix", 10))
        self.propose("decline")
        self.later()
        declined = self.entry()
        self.propose("lapse", verdict="retire")
        self.assertEqual(self.entry(), declined)
        self.assertFalse(cuts.admits(self.entry(), "fix", 10))
        self.propose("decline")
        self.propose("lapse")
        self.assertFalse(cuts.admits(self.entry(), "fix", 100))

    def test_a_target_declined_for_good_is_not_open_though_it_was_once_approved(self) -> None:
        self.propose("decline")
        self.assertEqual(cuts.open_ids(cuts.load(self.root), FORGE, ["rule:R-2"]), [RULE, "rule:R-2"])
        self.propose("decline", verdict="retire")
        self.assertEqual(cuts.open_ids(cuts.load(self.root), FORGE, [RULE, "rule:R-2"]), ["rule:R-2"])
        self.assertEqual(cuts.open_ids(cuts.load(self.root), HRSE, [RULE]), [RULE])

    def test_one_target_in_two_repos_is_two_entries(self) -> None:
        self.propose("decline")
        self.call("decline", "--id", RULE, "--repo", HRSE, "--verdict", "fix", "--change", "x")
        self.assertEqual([entry["times"] for entry in cuts.load(self.root)], [1, 1])

    def test_the_notes_say_what_is_not_done_and_why(self) -> None:
        self.call("decline", "--id", RULE, "--repo", FORGE, "--verdict", "fix", "--change", "two\nlines",
                  "--reason", "it pays for itself", "--revisit", "after 1.0")
        notes = (self.root / cuts.NOTES).read_text(encoding="utf-8")
        for text in (RULE, "fix, two lines", "Why: it pays for itself", "Revisit when: after 1.0"):
            self.assertIn(text, notes)
        self.assertEqual(sorted(p.name for p in self.root.iterdir() if p.is_file()), ["cuts.json", "cuts.md"])

    def test_bad_arguments_and_a_bad_file_are_refused(self) -> None:
        for change in (("--id", "R-0001"), ("--repo", "forge"), ("--verdict", "cut"), ("--signal", "nan")):
            args = {"--id": RULE, "--repo": FORGE, "--verdict": "fix", "--change": "x", **dict([change])}
            with self.subTest(change):
                try:
                    code = self.call("decline", *(part for pair in args.items() for part in pair))[0]
                except SystemExit as exc:  # argparse's own refusal
                    code = exc.code
                self.assertEqual((code, cuts.load(self.root)), (2, []))
        self.propose("decline")
        good = json.loads((self.root / cuts.CUTS).read_text(encoding="utf-8"))
        for entries in ([{**good["entries"][0], "permanent": 1}], good["entries"] * 2, [{"id": RULE}]):
            (self.root / cuts.CUTS).write_text(json.dumps({"schema": 1, "entries": entries}), encoding="utf-8")
            with self.assertRaises(ledger.LedgerError):
                cuts.load(self.root)
        (self.root / cuts.CUTS).write_text("{", encoding="utf-8")
        self.assertEqual(self.propose("decline"), 2)


class NewestTests(Case):
    def test_settle_refuses_an_older_folder_and_names_the_newest(self) -> None:
        before = (self.old / ledger.LEDGER).read_bytes()
        code, shown = self.call("settle", "--id", RULE, "--repo", FORGE, "--verdict", "fix", "--status", "closed",
                                folder=self.old)
        self.assertEqual((code, "use forge-v0.2.0" in shown), (2, True))
        self.assertEqual([p.name for p in self.old.iterdir()], ["ledger.json"])
        self.assertEqual((self.old / ledger.LEDGER).read_bytes(), before)

    def test_every_review_writes_the_same_entries_under_its_own_date(self) -> None:
        self.assertEqual(self.propose("decline", folder=self.old), 0)
        self.assertEqual((self.entry()["date"][:10], self.entry()["times"]), ("2026-12-01", 1))
        self.assertEqual(self.propose("decline"), 0)
        self.assertEqual((self.entry()["date"][:10], self.entry()["times"]), ("2026-12-02", 2))
        self.assertEqual(self.call("reopen", "--id", RULE, "--repo", FORGE, folder=self.old)[0], 0)
        self.assertEqual(self.propose("decline", folder=self.root / "none"), 2)

    def test_settle_reads_each_repos_own_newest_ledger(self) -> None:
        other = review_folder(self.root, "hrse-v3.0.0", 3, [measure.row("state", "belt", "host", {})], HRSE)
        settle = ("--verdict", "keep", "--status", "open")
        self.assertEqual(self.call("settle", "--id", RULE, "--repo", FORGE, *settle)[0], 0)  # the newest that covers forge
        self.assertEqual(self.call("settle", "--id", "state:belt", "--repo", "host", *settle)[0], 2)
        self.assertEqual(self.call("settle", "--id", "state:belt", "--repo", "host", *settle, folder=other)[0], 0)


class SettleTests(Case):
    def settle(self, status: str, row_id: str = RULE, verdict: str = "fix", folder: Path | None = None) -> int:
        return self.call("settle", "--id", row_id, "--repo", FORGE, "--verdict", verdict, "--status", status,
                         folder=folder)[0]

    def test_a_kept_row_is_closed_and_the_next_review_does_not_carry_it(self) -> None:
        def carried() -> list[str]:
            rows: list[dict] = []
            ledger.carry(rows, json.loads((self.new / ledger.LEDGER).read_text(encoding="utf-8"))["rows"])
            return [row["id"] for row in rows]

        self.assertEqual(self.settle("open"), 0)
        self.assertEqual(carried(), [RULE])
        self.assertEqual(self.settle("closed"), 0)
        self.assertEqual(carried(), [])
        self.assertEqual(self.settle("open", "rule:R-9"), 2)

    def test_a_yes_or_a_finished_target_ends_its_entry(self) -> None:
        for command in ("decline", "lapse"):
            for status in ("open", "closed"):
                with self.subTest(command=command, status=status):
                    self.propose(command)
                    self.assertEqual((self.settle(status), cuts.load(self.root)), (0, []))
        self.propose("lapse")
        self.assertEqual((self.settle("closed", verdict="keep"), cuts.load(self.root)), (0, []))

    def test_keeping_a_target_agrees_with_its_decline(self) -> None:
        self.propose("decline")
        self.assertEqual((self.settle("closed", verdict="keep"), self.entry()["times"]), (0, 1))

    def test_a_permanent_target_is_not_settled_open_until_it_is_reopened(self) -> None:
        self.propose("decline")
        self.propose("decline", verdict="retire")
        self.assertEqual((self.settle("open"), self.settle("closed"), self.entry()["permanent"]), (2, 0, True))
        self.call("reopen", "--id", RULE, "--repo", FORGE)
        self.assertEqual((self.settle("open"), self.entry()), (0, None))

    def test_a_target_without_a_row_is_settled_by_its_entry(self) -> None:
        note = ("--id", "memory:a_note.md", "--repo", "host", "--verdict", "retire")
        self.call("decline", *note, "--change", "x")
        self.assertEqual(self.call("settle", *note, "--status", "open")[0], 2)
        self.assertEqual(cuts.open_ids(cuts.load(self.root), "host", []), ["memory:a_note.md"])
        self.assertEqual((self.call("settle", *note, "--status", "closed")[0], cuts.load(self.root)), (0, []))
        self.assertEqual(self.call("settle", *note, "--status", "closed")[0], 2)

    def test_the_entry_ends_though_another_repo_was_reviewed_later(self) -> None:
        other = review_folder(self.root, "hrse-v3.0.0", 3, [], HRSE)
        self.propose("decline", folder=other)
        self.assertEqual((self.settle("closed"), cuts.load(self.root)), (0, []))

    def test_a_by_hand_ledger_is_refused(self) -> None:
        hand = self.root / "hand"
        hand.mkdir()
        (hand / ledger.LEDGER).write_text(json.dumps({"repo": FORGE, "sha": "c", "review_date": "2027-01-01"}))
        self.assertEqual((self.settle("open", folder=hand), self.propose("decline", folder=hand)), (2, 2))


if __name__ == "__main__":
    unittest.main()
