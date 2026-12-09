"""harmonic-forge#1770: the shadow denial budget. Synthetic stores only."""
from __future__ import annotations

import contextlib
import io
import json
import os
import re
import shlex
import sys
import tempfile
import time
import unittest
from pathlib import Path
from unittest import mock

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE))
import budget  # noqa: E402
import decision_row  # noqa: E402
import gate_report  # noqa: E402
from test_gate import FORCE_CMD, KILL, MODE, SESSION, GateCase, R, gate  # noqa: E402

KLASS = "shared-state"
A = (KILL, MODE, KLASS)
B = ("tools/gh/l1_post.py", "post (every --kind)", "external-publish")


def row(outcome: str, key: tuple = A, sid: str = SESSION, reason: str | None = None) -> dict:
    return decision_row.row(outcome, tool=key[0], mode=key[1], klass=key[2], sid=sid, reason=reason)


def prompt(reason: str = "operator", sid: str = SESSION) -> dict:
    return decision_row.row("prompt", sid=sid, reason=reason)


class StoreCase(unittest.TestCase):
    def setUp(self) -> None:
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.store = Path(tmp.name)
        self.log = self.store / "decisions.jsonl"

    def write(self, *rows: dict) -> None:
        for r in rows:
            decision_row.append(self.log, r)

    def rows(self) -> list[dict]:
        return [json.loads(line) for line in self.log.read_text().splitlines()] if self.log.exists() else []

    def shadows(self) -> list[dict]:
        return [r for r in self.rows() if r["outcome"] == "budget-shadow"]


class Runs(StoreCase):
    # TC2 (AC2)
    def test_an_operator_prompt_ends_every_run_in_the_session(self) -> None:
        found = budget.runs([row("refused")] * 3 + [prompt()] + [row("refused-backstop")] * 2)
        self.assertEqual(found["runs"][A], [3, 2])

    # TC1b (AC1): an injected or headless prompt ends nothing
    def test_a_non_operator_prompt_ends_nothing(self) -> None:
        for reason in ("injected:a-background-task-or", "headless"):
            with self.subTest(reason=reason):
                found = budget.runs([row("refused")] * 2 + [prompt(reason)] + [row("refused")] * 2)
                self.assertEqual(found["runs"][A], [4])

    # TC3 (AC3)
    def test_a_passing_row_ends_its_own_key_only(self) -> None:
        found = budget.runs([row("refused"), row("refused", B), row("refused"), row("precheck"),
                             row("refused", B), row("refused")])
        self.assertEqual(found["runs"][A], [2, 1])
        self.assertEqual(found["runs"][B], [2])

    # TC4b
    def test_the_no_session_bucket_is_counted_apart(self) -> None:
        found = budget.runs([row("refused-backstop", sid=budget.NO_SESSION)] * 5)
        self.assertEqual(found["runs"], {})
        self.assertEqual(found["no_session"], 5)

    def test_a_session_with_no_operator_prompt_is_counted(self) -> None:
        found = budget.runs([row("refused"), row("refused", sid="other"), prompt(sid="other")])
        self.assertEqual(found["sessions_without_prompt"], 1)


class ShadowCheck(StoreCase):
    def refuse(self, key: tuple = A, sid: str = SESSION) -> int | None:
        self.write(row("refused", key, sid))
        return budget.shadow_check(self.store, sid, *key)

    # TC4 (AC4)
    def test_the_third_refusal_writes_one_shadow_row_and_the_fourth_none(self) -> None:
        self.assertIsNone(self.refuse())
        self.assertIsNone(self.refuse())
        self.assertEqual(self.refuse(), 3)
        self.assertIsNone(self.refuse())
        shadows = self.shadows()
        self.assertEqual(len(shadows), 1)
        self.assertRegex(shadows[0]["reason"], r"^3@[0-9.]+$")
        self.assertIsNone(shadows[0]["tuid"])
        self.assertEqual(shadows[0]["session"], decision_row.digest(SESSION))

    def test_an_interleaved_crossing_still_writes_exactly_one(self) -> None:
        """Two parallel refusals each read a run of 4: a write at >= 3 with
        none in the run catches it, a write at exactly 3 would miss it."""
        self.write(*[row("refused")] * 4)
        self.assertEqual(budget.shadow_check(self.store, SESSION, *A), 4)
        self.assertIsNone(budget.shadow_check(self.store, SESSION, *A))
        self.assertEqual(len(self.shadows()), 1)

    def test_an_operator_prompt_starts_a_new_run_that_can_shadow_again(self) -> None:
        for _ in range(3):
            self.refuse()
        self.write(prompt())
        for _ in range(3):
            self.refuse()
        self.assertEqual(len(self.shadows()), 2)

    def test_an_injected_prompt_does_not_reset(self) -> None:
        for _ in range(2):
            self.refuse()
        self.write(prompt("injected:a-background-task-or"))
        self.assertEqual(self.refuse(), 3)

    def test_other_keys_and_sessions_do_not_count(self) -> None:
        self.refuse()
        self.refuse(B)
        self.refuse(sid="other")
        self.write(row("refused", sid="other"))
        self.assertIsNone(self.refuse())
        self.assertEqual(self.shadows(), [])

    # TC4b
    def test_the_no_session_bucket_never_shadows(self) -> None:
        for _ in range(5):
            self.assertIsNone(self.refuse(sid=budget.NO_SESSION))
        self.assertEqual(self.shadows(), [])

    # TC4c
    def test_a_fifo_log_returns_promptly_and_writes_nothing(self) -> None:
        os.mkfifo(self.log)
        started = time.monotonic()
        self.assertIsNone(budget.shadow_check(self.store, SESSION, *A))
        self.assertLess(time.monotonic() - started, 1.0)

    def test_an_oversized_log_is_read_only_to_its_cap(self) -> None:
        self.write(*[row("refused")] * 3)
        with self.log.open("a") as fh:
            filler = json.dumps(row("precheck", B)) + "\n"
            fh.write(filler * (budget.TAIL_MAX_BYTES // len(filler) + 10))
        self.write(row("refused"))
        started = time.monotonic()
        # The three older refusals sit past the cap: only the newest is seen.
        self.assertIsNone(budget.shadow_check(self.store, SESSION, *A))
        self.assertLess(time.monotonic() - started, 2.0)

    def test_an_expired_deadline_reads_nothing(self) -> None:
        self.write(*[row("refused")] * 3)
        self.assertIsNone(budget.shadow_check(self.store, SESSION, *A, deadline=time.monotonic() - 1))


class GateSites(GateCase):
    """Both refusal sites call the check, and neither refusal changes."""

    def shadows(self) -> list[dict]:
        return [r for r in self.rows() if r["outcome"] == "budget-shadow"]

    def test_the_gate_writes_one_shadow_row_at_the_third_refusal(self) -> None:
        for _ in range(4):
            self.assertIsNotNone(self.decide(FORCE_CMD))
        self.assertEqual(len(self.shadows()), 1)

    # TC4: the deny text is byte-identical with and without the check
    def test_the_refusal_text_is_identical_with_the_check_disabled(self) -> None:
        with mock.patch.object(budget, "shadow_check", return_value=None):
            without = [self.decide(FORCE_CMD) for _ in range(3)]
        with_check = [self.decide(FORCE_CMD) for _ in range(3)]
        def masked(text: str) -> str:  # the refusal id differs per call by design
            rid = re.search(r"Refusal id: (\S+?)\.", text).group(1)
            return text.replace(rid, "<rid>")
        self.assertEqual(len({masked(t) for t in without + with_check}), 1)

    # TC4c
    def test_a_raising_check_still_refuses(self) -> None:
        with mock.patch.object(budget, "shadow_check", side_effect=RuntimeError("boom")):
            self.assertIsNotNone(self.decide(FORCE_CMD))

    def test_the_backstop_writes_one_shadow_row_at_the_third_refusal(self) -> None:
        argv = shlex.split(FORCE_CMD)[2:]
        with mock.patch.object(R, "_test_targets_real_store", return_value=False):
            for _ in range(3):
                self.assertIsNotNone(R.consume(KILL, argv, cwd=self.repo))
        shadows = self.shadows()
        self.assertEqual(len(shadows), 1)
        self.assertRegex(shadows[0]["reason"], r"^3@[0-9.]+$")

    def test_a_raising_check_still_refuses_at_the_backstop(self) -> None:
        argv = shlex.split(FORCE_CMD)[2:]
        with mock.patch.object(budget, "shadow_check", side_effect=RuntimeError("boom")):
            self.assertIsNotNone(R.consume(KILL, argv, cwd=self.repo))


class Report(GateCase):
    # TC5 (AC5)
    def test_budget_report_has_counts_and_no_identifying_field(self) -> None:
        store = self.root / "store"
        for r in [row("refused")] * 3 + [row("budget-shadow", reason="3"), prompt()] + \
                [row("refused-backstop", sid=budget.NO_SESSION)] * 2:
            decision_row.append(store / "decisions.jsonl", r)
        with contextlib.redirect_stdout(io.StringIO()) as out:
            self.assertEqual(gate_report.main(["--budget"]), 0)
        text = out.getvalue()
        self.assertIn(f"{KILL}\t{MODE}\t{KLASS}\t1\t3\t1\t0\t0\t3:1", text)
        self.assertIn("budget-shadow rows\t1", text)
        self.assertIn("no-session refusals (not counted as runs)\t2", text)
        for token in (SESSION, decision_row.digest(SESSION), "tuid", "fp"):
            self.assertNotIn(token, text)

    # TC5: neither new outcome is a new case or a pair
    def test_new_cases_skips_both_new_outcomes(self) -> None:
        recent = [row("budget-shadow", reason="3"), prompt()]
        cases, pairs = gate_report.new_cases(recent, recent, {"pairs": [], "cases": []})
        self.assertEqual(cases, [])
        self.assertEqual(pairs, set())

    def test_the_default_table_leaves_prompt_rows_out_of_its_total(self) -> None:
        store = self.root / "store"
        for r in (row("refused"), prompt(), prompt()):
            decision_row.append(store / "decisions.jsonl", r)
        with contextlib.redirect_stdout(io.StringIO()) as out:
            gate_report.main([])
        self.assertIn("total\t1", out.getvalue())
        self.assertNotIn("\tprompt\t", out.getvalue())


def _race(store: str, barrier) -> None:
    barrier.wait()
    budget.shadow_check(Path(store), SESSION, *A)


class PassOneFixes(StoreCase):
    """harmonic-forge#1770 preclose pass 1 survivors."""

    def test_parallel_refusals_write_one_shadow_row(self) -> None:
        import multiprocessing  # noqa: PLC0415
        ctx = multiprocessing.get_context("fork")
        for trial in range(8):
            with self.subTest(trial=trial):
                self.log.unlink(missing_ok=True)
                self.write(*[row("refused")] * 4)
                barrier = ctx.Barrier(4)
                procs = [ctx.Process(target=_race, args=(str(self.store), barrier)) for _ in range(4)]
                for proc in procs:
                    proc.start()
                for proc in procs:
                    proc.join(10)
                self.assertEqual(len(self.shadows()), 1)

    def test_a_shadow_row_landing_after_a_reset_does_not_cover_the_next_run(self) -> None:
        self.write(*[row("refused")] * 3)
        first = self.rows()[0]["ts"]
        self.write(prompt(), row("budget-shadow", reason=f"3@{first!r}"), *[row("refused")] * 3)
        self.assertEqual(budget.shadow_check(self.store, SESSION, *A), 3)
        self.assertEqual(len(self.shadows()), 2)

    def test_every_passing_outcome_resets_its_key_on_both_paths(self) -> None:
        for outcome in ("precheck", "allowed-receipt", "allowed-override", "ran-ok"):  # AC3, by name
            with self.subTest(outcome=outcome):
                self.log.unlink(missing_ok=True)
                self.write(row("refused"), row("refused"), row(outcome), row("refused", B), row("refused"))
                self.assertEqual(budget.current_run(self.log, SESSION, A), (1, False))
                self.assertIsNone(budget.shadow_check(self.store, SESSION, *A))
                found = budget.runs(self.rows())
                self.assertEqual(found["runs"][A], [2, 1])
                self.assertEqual(found["runs"][B], [1])

    def test_a_malformed_row_is_skipped_on_both_paths(self) -> None:
        bad = [{**row("refused"), "class": ["x"]}, {**row("refused"), "outcome": ["refused"]},
               {**row("refused"), "class": {"x": 1}}]
        found = budget.runs([row("refused"), *bad, row("refused")])
        self.assertEqual(found["runs"][A], [2])
        self.write(row("refused"), row("refused"), *bad)
        self.write(row("refused"))
        self.assertEqual(budget.shadow_check(self.store, SESSION, *A), 3)

    def test_a_run_straddling_the_window_keeps_its_length(self) -> None:
        old = [{**row("refused"), "ts": 100.0}, {**row("refused"), "ts": 101.0}]
        found = budget.runs([*old, {**row("refused"), "ts": 200.0}], since=150.0)
        self.assertEqual(found["runs"][A], [3])
        ended = budget.runs([*old, {**row("precheck"), "ts": 102.0}], since=150.0)
        self.assertEqual(ended["runs"], {})

    def test_the_deadline_holds_per_row(self) -> None:
        self.write(*[row("refused")] * 5)
        clock = iter([0.0] + [10.0] * 50)
        with mock.patch.object(budget.time, "monotonic", side_effect=lambda: next(clock)):
            self.assertEqual(list(budget._tail_lines(self.log, 5.0)), [])


class ReportFixes(GateCase):
    """harmonic-forge#1770 preclose pass 1: the --budget report."""

    def report(self, *rows: dict) -> str:
        store = self.root / "store"
        for r in rows:
            decision_row.append(store / "decisions.jsonl", r)
        with contextlib.redirect_stdout(io.StringIO()) as out:
            self.assertEqual(gate_report.main(["--budget"]), 0)
        return out.getvalue()

    def test_the_report_prints_the_run_length_distribution(self) -> None:
        runs = [1, 2, 3]
        rows = []
        for n in runs:
            rows += [row("refused")] * n + [prompt()]
        self.assertIn(f"{KILL}\t{MODE}\t{KLASS}\t3\t3\t1\t0\t0\t1:1,2:1,3:1", self.report(*rows))

    def test_a_malformed_class_does_not_crash_the_report(self) -> None:
        text = self.report(row("refused"), {**row("refused"), "class": ["x"]}, row("refused"))
        self.assertIn(f"{KILL}\t{MODE}\t{KLASS}\t1\t2", text)


if __name__ == "__main__":
    unittest.main()
