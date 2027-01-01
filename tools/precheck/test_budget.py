"""harmonic-forge#1770: the shadow denial budget. Synthetic stores only."""
from __future__ import annotations

import contextlib
import io
import json
import os
import random
import re
import shlex
import subprocess
import sys
import tempfile
import time
import unittest
from pathlib import Path
from unittest import mock

os.environ["HARMONIC_FORGE_TESTING"] = "1"  # the guards it starts never write the real refusal log

HERE = Path(__file__).resolve().parent
FORGE = HERE.parents[1]
sys.path.insert(0, str(HERE))
import budget
import decision_row
import gate_report
from test_gate import FORCE_CMD, KILL, MODE, SESSION, GateCase, R

KLASS = "shared-state"
A = (KILL, MODE, KLASS)
B = ("tools/gh/l1_post.py", "post (every --kind)", "external-publish")


def row(outcome: str, key: tuple = A, sid: str = SESSION, reason: str | None = None,
        tuid: str | None = None) -> dict:
    return decision_row.row(outcome, tool=key[0], mode=key[1], klass=key[2], sid=sid, reason=reason, tuid=tuid)


def prompt(reason: str = "operator", sid: str = SESSION) -> dict:
    return decision_row.row("prompt", sid=sid, reason=reason)


class StoreCase(unittest.TestCase):
    def setUp(self) -> None:
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.store = Path(tmp.name)
        self.log = self.store / "decisions.jsonl"

    def write(self, *rows: dict) -> int | None:
        end = None
        for r in rows:
            end = decision_row.append(self.log, r)
        return end

    def refuse(self, key: tuple = A, sid: str = SESSION, tuid: str | None = None) -> int | None:
        end = self.write(row("refused", key, sid, tuid=tuid))
        return budget.shadow_check(self.store, sid, *key, end=end)

    def rows(self) -> list[dict]:
        return [json.loads(line) for line in self.log.read_text().splitlines()] if self.log.exists() else []

    def shadows(self) -> list[dict]:
        return [r for r in self.rows() if r["outcome"] == "budget-shadow"]

    def filler(self, nbytes: int) -> None:
        """Other-session rows past `nbytes`, written in one go."""
        line = json.dumps(row("precheck", B, sid="other"), sort_keys=True) + "\n"
        with self.log.open("a") as fh:
            fh.write(line * (nbytes // len(line) + 10))


class Append(StoreCase):
    def test_append_returns_the_end_offset_of_its_own_row(self) -> None:
        first = self.write(row("refused"))
        second = self.write(prompt())
        data = self.log.read_bytes()
        self.assertEqual(second, len(data))
        self.assertEqual(data[first - 1:first], b"\n")
        self.assertEqual(json.loads(data[:first])["outcome"], "refused")

    def test_regular_only_skips_a_fifo_without_blocking(self) -> None:
        os.mkfifo(self.log)
        started = time.monotonic()
        self.assertIsNone(decision_row.append(self.log, prompt(), regular_only=True))
        self.assertLess(time.monotonic() - started, 1.0)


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
        """Only an `operator` prompt row counts: a refusing session whose only
        prompt rows are `headless` or `injected:` still has no operator prompt."""
        found = budget.runs([row("refused"), prompt("headless"), prompt("injected:a-background-task-or"),
                             row("refused", sid="other"), prompt(sid="other")])
        self.assertEqual(found["sessions_without_prompt"], 1)

    def test_tail_lines_keeps_a_row_cut_by_a_chunk_boundary(self) -> None:
        """A row straddling two backward chunks comes back whole (the carry)."""
        self.write(row("refused"), prompt(), row("precheck", B), row("refused", B), prompt("headless"))
        data = self.log.read_bytes()
        with mock.patch.object(budget, "CHUNK", 37):
            items = list(budget._tail_lines(self.log, len(data), time.monotonic() + 60))
        self.assertEqual(items[-1], (b"", True))
        self.assertEqual([line for line, _ in items[:-1]], list(reversed(data.splitlines())))
        self.assertTrue(all(not complete for _, complete in items[:-1]))


class RewrittenPrecheck(StoreCase):
    """harmonic-forge#1452: a rewrite is a skipped precheck, so it ends no run."""

    def test_a_failed_rewrite_leaves_the_run_open(self) -> None:
        loop = [row("refused"), row("rewritten-precheck"), row("ran-failed")]
        self.assertEqual(budget.runs(loop * 2 + [row("refused")])["runs"][A], [3])

    def test_a_clean_rewrite_ends_the_run(self) -> None:
        found = budget.runs([row("refused"), row("rewritten-precheck"), row("ran-ok"), row("refused")])
        self.assertEqual(found["runs"][A], [1, 1])


class ShadowCheck(StoreCase):
    # TC4 (AC4)
    def test_the_third_refusal_writes_one_shadow_row_and_the_fourth_none(self) -> None:
        self.assertIsNone(self.refuse())
        self.assertIsNone(self.refuse())
        self.assertEqual(self.refuse(), 3)
        self.assertIsNone(self.refuse())
        shadows = self.shadows()
        self.assertEqual(len(shadows), 1)
        self.assertEqual(shadows[0]["reason"], "3")
        self.assertIsNone(shadows[0]["tuid"])
        self.assertEqual(shadows[0]["session"], decision_row.digest(SESSION))
        self.assertEqual(list(self.store.iterdir()), [self.log])  # no lock, no call file

    def test_refusals_checked_in_any_order_write_exactly_one(self) -> None:
        """Parallel refusals each check from their own row: only the one at
        position 3 writes, whichever order the checks run in."""
        ends = [self.write(row("refused")) for _ in range(5)]
        for end in reversed(ends):
            budget.shadow_check(self.store, SESSION, *A, end=end)
        self.assertEqual(len(self.shadows()), 1)

    def test_parallel_refusals_write_one_shadow_row(self) -> None:
        import multiprocessing
        ctx = multiprocessing.get_context("fork")
        for trial in range(6):
            with self.subTest(trial=trial):
                self.log.unlink(missing_ok=True)
                barrier = ctx.Barrier(6)
                procs = [ctx.Process(target=_race, args=(str(self.store), barrier)) for _ in range(6)]
                for proc in procs:
                    proc.start()
                for proc in procs:
                    proc.join(10)
                self.assertEqual(len(self.shadows()), 1)

    def test_rows_written_after_the_refusal_are_never_read(self) -> None:
        """Pass 2 #6: a prompt or passing row logged after the third refusal
        but before its check does not hide the crossing."""
        self.write(row("refused"), row("refused"))
        end = self.write(row("refused"))
        self.write(prompt(), row("precheck"))
        self.assertEqual(budget.shadow_check(self.store, SESSION, *A, end=end), 3)

    def test_a_run_continuing_past_a_cut_read_writes_no_second_row(self) -> None:
        """Pass 2 #1: an afk run already shadowed keeps refusing while more
        than the cap of other rows lands; no later refusal writes again."""
        for _ in range(3):
            self.refuse()
        self.filler(budget.TAIL_MAX_BYTES)
        for _ in range(5):
            self.assertIsNone(self.refuse())
        self.assertEqual(len(self.shadows()), 1)

    def test_a_cut_read_at_the_third_refusal_writes_nothing_and_is_reported(self) -> None:
        """The run still reaches 3 in `runs()`, so the report's two raw counts
        (runs reaching 3, shadow rows) show the miss."""
        self.refuse()
        self.filler(budget.TAIL_MAX_BYTES)
        self.refuse()
        self.assertIsNone(self.refuse())
        self.assertEqual(self.shadows(), [])
        self.assertEqual(budget.runs(self.rows())["runs"][A], [3])

    def test_an_expired_deadline_writes_nothing(self) -> None:
        self.write(row("refused"), row("refused"))
        end = self.write(row("refused"))
        self.assertIsNone(budget.shadow_check(self.store, SESSION, *A, end=end, deadline=time.monotonic() - 1))
        self.assertEqual(self.shadows(), [])

    def test_two_runs_with_one_timestamp_each_shadow(self) -> None:
        """Pass 2 #1: run identity is a position, not a first-refusal ts."""
        with mock.patch.object(decision_row.time, "time", return_value=1000.0):
            for _ in range(3):
                self.refuse()
            self.write(prompt())
            for _ in range(3):
                self.refuse()
        self.assertEqual(len(self.shadows()), 2)

    def test_no_offset_or_a_foreign_row_at_the_offset_writes_nothing(self) -> None:
        self.write(row("refused"), row("refused"))
        end = self.write(row("refused"))
        self.assertIsNone(budget.shadow_check(self.store, SESSION, *A, end=None))
        self.assertIsNone(budget.shadow_check(self.store, SESSION, *B, end=end))
        self.assertIsNone(budget.shadow_check(self.store, "other", *A, end=end))
        self.assertEqual(self.shadows(), [])

    def test_a_refusal_on_another_key_at_the_offset_writes_nothing(self) -> None:
        """The offset names a refusal on B while A already has three refusals
        before it in the session: the row at the offset is not A's refusal,
        so nothing is placed and nothing is written."""
        self.write(row("refused"), row("refused"), row("refused"))
        end = self.write(row("refused", B))
        self.assertIsNone(budget.position(self.log, SESSION, A, end))
        self.assertIsNone(budget.shadow_check(self.store, SESSION, *A, end=end))
        self.assertEqual(self.shadows(), [])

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
        self.assertIsNone(budget.shadow_check(self.store, SESSION, *A, end=10))
        self.assertLess(time.monotonic() - started, 1.0)


def _race(store: str, barrier) -> None:
    barrier.wait()
    path = Path(store) / "decisions.jsonl"
    end = decision_row.append(path, row("refused"))
    budget.shadow_check(Path(store), SESSION, *A, end=end)


class Boundaries(StoreCase):
    """AC3 on the refusal path, and the one boundary rule both readers share."""

    # TC3 (AC3), pass 2 #4: a pass on another key never resets this one
    def test_a_pass_on_another_key_leaves_the_shadow_check_counting(self) -> None:
        self.refuse()
        self.refuse()
        self.write(row("precheck", B), row("allowed-receipt", B))
        self.assertEqual(self.refuse(), 3)
        self.assertEqual(len(self.shadows()), 1)

    def test_every_passing_outcome_resets_its_key_on_both_paths(self) -> None:
        for outcome in ("precheck", "allowed-receipt", "allowed-override", "ran-ok"):  # AC3, by name
            with self.subTest(outcome=outcome):
                self.log.unlink(missing_ok=True)
                self.write(row("refused"), row("refused"), row(outcome), row("refused", B))
                self.assertIsNone(self.refuse())
                self.assertEqual(self.shadows(), [])
                found = budget.runs(self.rows())
                self.assertEqual(found["runs"][A], [2, 1])
                self.assertEqual(found["runs"][B], [1])

    def test_a_pass_sharing_the_refusals_tuid_is_a_boundary(self) -> None:
        """Sticky-wicket PATCH survivor 1: a row's role depends on that row
        alone, so a `precheck` logged under the tuid of a later refusal still
        ends the run (the compound-command undercount is the enforcement
        issue's). Five validate-then-run retries are five runs of 1."""
        results = []
        for n in range(5):
            self.write(row("precheck", tuid=f"t{n}"))
            results.append(self.refuse(tuid=f"t{n}"))
        self.assertEqual(results, [None] * 5)
        self.assertEqual(budget.runs(self.rows())["runs"][A], [1] * 5)

    def test_a_pass_with_another_tuid_still_resets(self) -> None:
        self.refuse(tuid="t0")
        self.refuse(tuid="t1")
        self.write(row("precheck", tuid="t2"))
        self.assertIsNone(self.refuse(tuid="t3"))
        self.assertEqual(budget.runs(self.rows())["runs"][A], [2, 1])

    def test_runs_and_the_scan_agree_on_one_log(self) -> None:
        """Pass 2 #4: every refusal's scanned position equals the open run
        `runs()` reports at that row (capped at THRESHOLD + 1)."""
        script = ["refused", "refused", "pB", "refused", "passA", "refused", "injected", "refused",
                  "refused", "tuidpass", "operator", "refused", "refused-backstop", "otherA", "refused",
                  "refused", "ran-ok", "refused"]
        written: list[dict] = []
        for n, step in enumerate(script):
            if step in ("refused", "refused-backstop"):
                r = row(step, tuid=f"t{n}")
            elif step == "pB":
                r = row("precheck", B, tuid=f"t{n}")
            elif step == "passA":
                r = row("allowed-receipt", tuid=f"t{n}")
            elif step == "tuidpass":
                written.append(row("precheck", tuid=f"t{n}"))
                self.write(written[-1])
                r = row("refused", tuid=f"t{n}")
            elif step == "ran-ok":
                r = row("ran-ok", tuid=f"t{n}")
            elif step == "otherA":
                r = row("allowed-receipt", sid="other")
            else:
                r = prompt("operator" if step == "operator" else "injected:x")
            written.append(r)
            end = self.write(r)
            if r["outcome"] in budget.REFUSED:
                with self.subTest(step=n):
                    expected = budget.runs(written)["runs"][A][-1]
                    self.assertEqual(budget.position(self.log, SESSION, A, end),
                                     min(expected, budget.THRESHOLD + 1))


class ReforgePassOne(StoreCase):
    """Reforge pass 1 at 3e2a12bd: one `_walk` places every refusal for both
    readers. The shadow-row crediting it added is gone (sticky-wicket PATCH,
    survivor 2)."""

    def test_a_headless_prompt_resets_nothing_on_either_path(self) -> None:
        """#1: the scan path is exercised with `headless`, not only `injected:`."""
        self.refuse()
        self.refuse()
        self.write(prompt("headless"))
        self.assertEqual(self.refuse(), 3)
        self.assertEqual(budget.runs(self.rows())["runs"][A], [3])

    def test_an_operator_prompt_ends_every_key_on_both_paths(self) -> None:
        """#15: two keys open when the prompt lands; both reset."""
        self.refuse()
        self.refuse(B)
        self.refuse()
        self.refuse(B)
        self.write(prompt())
        self.assertIsNone(self.refuse())
        self.assertIsNone(self.refuse(B))
        self.assertEqual(self.shadows(), [])
        found = budget.runs(self.rows())
        self.assertEqual(found["runs"][A], [2, 1])
        self.assertEqual(found["runs"][B], [2, 1])

    def test_shadow_rows_change_nothing_runs_returns(self) -> None:
        """Sticky-wicket PATCH survivor 2 (replaces the #2 and #9 crediting
        tests): no shadow row is matched to a run, so `runs()` returns the
        same with the shadow rows in the log as without them."""
        log = ([row("refused")] * 3 + [prompt()] + [row("refused")] * 4 + [prompt()]
               + [row("budget-shadow", reason="3")])
        self.assertEqual(budget.runs(log), budget.runs([r for r in log if r["outcome"] != "budget-shadow"]))
        self.assertEqual(set(budget.runs(log)), {"runs", "no_session", "sessions_without_prompt"})

    def test_two_writers_on_one_key_agree_on_every_position(self) -> None:
        """#4: a foreground validate-then-post (precheck(T) ... refused(T))
        with a background refusal landing between its two rows. The precheck
        is a boundary whatever refusal follows it (survivor 1), so the scan
        and the report place every refusal the same way."""
        self.refuse(tuid="t0")
        self.refuse(tuid="t1")
        self.write(row("precheck", tuid="T"))
        ends = [self.write(row("refused", tuid="x")), self.write(row("refused", tuid="T")),
                self.write(row("refused", tuid="y"))]
        scanned = [budget.position(self.log, SESSION, A, end) for end in ends]
        self.assertEqual(scanned, [1, 2, 3])
        self.assertEqual(budget.runs(self.rows())["runs"][A], [2, 3])

    def test_a_refused_commands_pass_on_another_key_is_a_boundary(self) -> None:
        """#5, reversed by survivor 1: precheck(T) on A ends A's run even when
        the same command is then refused on B."""
        self.refuse()
        self.refuse()
        self.write(row("precheck", tuid="T"))
        self.refuse(B, tuid="T")
        self.assertIsNone(self.refuse())
        self.assertEqual(budget.runs(self.rows())["runs"][A], [2, 1])
        self.assertEqual(budget.runs(self.rows())["runs"][B], [1])

    def test_no_row_is_written_past_the_deadline(self) -> None:
        """#12: the deadline bounds the shadow write, not only the read."""
        end = self.write(row("refused"))
        with mock.patch.object(budget, "position", return_value=budget.THRESHOLD):
            self.assertIsNone(budget.shadow_check(self.store, SESSION, *A, end=end,
                                                  deadline=time.monotonic() - 1))
        self.assertEqual(self.shadows(), [])

    def test_a_failed_shadow_write_is_not_reported_as_written(self) -> None:
        """#12: the append's result is checked."""
        self.write(row("refused"), row("refused"))
        end = self.write(row("refused"))
        with mock.patch.object(budget.decision_row, "append", return_value=None):
            self.assertIsNone(budget.shadow_check(self.store, SESSION, *A, end=end))

    def test_an_oversized_row_is_skipped_by_the_scan_as_by_the_report(self) -> None:
        """#13: one row-size limit for both readers. A prompt row past
        LINE_MAX_BYTES is no boundary for the scan, as the report drops it."""
        self.refuse()
        self.refuse()
        self.write({**prompt(), "pad": "x" * (gate_report.LINE_MAX_BYTES + 5)})
        self.assertEqual(self.refuse(), 3)
        self.assertEqual(len(self.shadows()), 1)

    def test_an_operator_prompt_before_the_window_counts_for_its_session(self) -> None:
        """#14: the prompt bounds the session's runs from before the window."""
        found = budget.runs([{**prompt(), "ts": 100.0}, {**row("refused"), "ts": 200.0}], since=150.0)
        self.assertEqual(found["sessions_without_prompt"], 0)


class InterleavedWriters(StoreCase):
    """Sticky-wicket PATCH survivor 1: several sessions, keys and same-session
    writers, interleaved in many orders, each refusal shadow-checked online as
    the gate does. For every order, each run reaching 3 has exactly one shadow
    row, and the run lengths add up to the refusals."""

    SESSIONS = (SESSION, "other")

    @staticmethod
    def writers() -> list[list[dict]]:
        s1, s2 = InterleavedWriters.SESSIONS
        return [
            # s1: a retry loop on A
            [row("refused", A, s1, tuid=f"r{n}") for n in range(4)],
            # s1: validate-then-run compound commands, refused on A and on B
            [row("precheck", A, s1, tuid="T"), row("refused", A, s1, tuid="T"),
             row("precheck", A, s1, tuid="U"), row("refused", B, s1, tuid="U"),
             row("precheck", B, s1, tuid="V"), row("refused", A, s1, tuid="V")],
            # s1: a B loop through an operator prompt
            [row("refused", B, s1, tuid="b0"), prompt(sid=s1)]
            + [row("refused", B, s1, tuid=f"b{n}") for n in range(1, 5)],
            # s2: A through a pass, with its own compound command
            [row("refused", A, s2, tuid=f"o{n}") for n in range(3)]
            + [row("allowed-receipt", A, s2, tuid="W"), row("refused", A, s2, tuid="W")]
            + [row("refused", A, s2, tuid=f"o{n}") for n in range(3, 6)],
            # s2: B through a headless prompt
            [row("refused", B, s2, tuid="p0"), prompt("headless", s2),
             row("precheck", B, s2, tuid="X"), row("refused", B, s2, tuid="X"),
             row("refused-backstop", B, s2), row("refused", B, s2, tuid="p1")],
        ]

    def orders(self) -> list[list[dict]]:
        writers = self.writers()
        out = [[r for w in writers for r in w], [r for w in reversed(writers) for r in w]]
        for seed in range(150):
            rng, queues, merged = random.Random(seed), [list(w) for w in writers], []
            while any(queues):
                merged.append(rng.choice([q for q in queues if q]).pop(0))
            out.append(merged)
        return out

    def test_every_order_gives_one_shadow_row_per_run_and_lengths_summing_to_refusals(self) -> None:
        for n, order in enumerate(self.orders()):
            with self.subTest(order=n):
                self.log.unlink(missing_ok=True)
                for r in order:
                    end = self.write(r)
                    if r["outcome"] in budget.REFUSED:
                        sid = next(s for s in self.SESSIONS if decision_row.digest(s) == r["session"])
                        budget.shadow_check(self.store, sid, r["tool"], r["mode"], r["class"], end=end)
                logged = self.rows()
                refusals = sum(1 for r in logged if r["outcome"] in budget.REFUSED)
                total = 0
                for sid in self.SESSIONS:
                    mine = [r for r in logged if r["session"] == decision_row.digest(sid)]
                    found = budget.runs(mine)["runs"]
                    total += sum(sum(lengths) for lengths in found.values())
                    for key in (A, B):
                        reached = sum(1 for length in found.get(key, []) if length >= budget.THRESHOLD)
                        shadows = sum(1 for r in mine
                                      if r["outcome"] == "budget-shadow" and budget._key(r) == key)
                        self.assertEqual(shadows, reached, (sid, key))
                self.assertEqual(total, refusals)


class Malformed(StoreCase):
    """Pass 1 #4 and pass 2 #7: one shared `_wellformed` on both paths."""

    def test_a_wrong_typed_field_is_skipped_on_both_paths(self) -> None:
        bad = [{**row("refused"), "class": ["x"]}, {**row("refused"), "outcome": ["refused"]},
               {**row("refused"), "class": {"x": 1}}]
        found = budget.runs([row("refused"), *bad, row("refused")])
        self.assertEqual(found["runs"][A], [2])
        self.write(row("refused"), row("refused"), *bad)
        self.assertEqual(self.refuse(), 3)

    def test_a_counted_row_needs_a_session_and_a_key(self) -> None:
        phantoms = [{**row("refused"), "session": None}, {**row("refused"), "tool": None},
                    {**row("refused"), "mode": None}, {**row("refused"), "class": None}]
        self.assertEqual(budget.runs(phantoms * 3)["runs"], {})

    def test_a_row_without_a_finite_ts_is_skipped_on_both_paths(self) -> None:
        for ts in (None, "1", float("nan"), float("inf"), True, 10 ** 401):
            with self.subTest(ts=ts):
                self.log.unlink(missing_ok=True)
                passing = {**row("precheck"), "ts": ts}
                self.assertEqual(budget.runs([row("refused"), passing, row("refused")])["runs"][A], [2])
                self.write(row("refused"), row("refused"), passing)
                self.assertEqual(self.refuse(), 3)


class GateSites(GateCase):
    """Both refusal sites call the check, and neither refusal changes."""

    def shadows(self) -> list[dict]:
        return [r for r in self.rows() if r["outcome"] == "budget-shadow"]

    def test_the_gate_writes_one_shadow_row_at_the_third_refusal(self) -> None:
        for _ in range(4):
            self.assertIsNotNone(self.decide(FORCE_CMD))
        self.assertEqual(len(self.shadows()), 1)
        self.assertEqual([r["outcome"] for r in self.rows()],
                         ["refused", "refused", "refused", "budget-shadow", "refused"])

    # TC4: the deny text is byte-identical with and without the check
    def test_the_refusal_text_is_identical_with_the_check_disabled(self) -> None:
        with mock.patch.object(budget, "shadow_check", return_value=None):
            without = [self.decide(FORCE_CMD) for _ in range(3)]
        with_check = [self.decide(FORCE_CMD) for _ in range(3)]
        self.assertEqual(len({_masked(t) for t in without + with_check}), 1)

    # TC4c
    def test_a_raising_check_still_refuses(self) -> None:
        with mock.patch.object(budget, "shadow_check", side_effect=RuntimeError("boom")):
            self.assertIsNotNone(self.decide(FORCE_CMD))

    def test_the_backstop_writes_one_shadow_row_at_the_third_refusal(self) -> None:
        argv = shlex.split(FORCE_CMD)[2:]
        with mock.patch.object(R, "_test_targets_real_store", return_value=False):
            for _ in range(4):
                self.assertIsNotNone(R.consume(KILL, argv, cwd=self.repo))
        shadows = self.shadows()
        self.assertEqual(len(shadows), 1)
        self.assertEqual(shadows[0]["reason"], "3")

    def test_a_raising_check_still_refuses_at_the_backstop(self) -> None:
        argv = shlex.split(FORCE_CMD)[2:]
        with mock.patch.object(R, "_test_targets_real_store", return_value=False), \
                mock.patch.object(budget, "shadow_check", side_effect=RuntimeError("boom")) as spy:
            self.assertIsNotNone(R.consume(KILL, argv, cwd=self.repo))
        spy.assert_called_once()  # the backstop reached the check that raised


#: Runs the real PreToolUse hook's `main` in a fresh interpreter, with the FORCE
#: grant store moved to a temp dir and, when argv[2] is "off", the check stubbed.
HOOK_RUNNER = """
import sys
from pathlib import Path
forge = Path(sys.argv[1])
for sub in ("tools/hooks", "tools/precheck", "tools/gh", "tools/lane"):
    sys.path.insert(0, str(forge / sub))
import force_grant
force_grant.FORCE_STATE_DIR = Path(sys.argv[3])
if sys.argv[2] == "off":
    import budget
    budget.shadow_check = lambda *a, **k: None
import precheck_gate
raise SystemExit(precheck_gate.main())
"""


class HookStdout(GateCase):
    """Pass 2 #5, AC4: the hook's stdout, as the harness reads it from a
    subprocess, is byte-identical with and without the check."""

    def run_hook(self, check: str) -> str:
        env = {**os.environ, "PRECHECK_GATE_DIR": str(self.root / "store"), "HF_CALLER_CWD": ""}
        # Redirected, so the hook refuses it rather than running its precheck
        # (harmonic-forge#1452).
        payload = json.dumps({"tool_name": "Bash", "tool_input": {"command": FORCE_CMD + " 2>&1"},
                              "session_id": SESSION, "cwd": str(self.repo)})
        proc = subprocess.run([sys.executable, "-c", HOOK_RUNNER, str(FORGE), check, str(self.root / "force")],
                              input=payload, capture_output=True, text=True, env=env, timeout=60, check=False)
        self.assertEqual(proc.returncode, 0, proc.stderr)
        return proc.stdout

    def test_the_hook_stdout_is_byte_identical_with_and_without_the_check(self) -> None:
        without = [self.run_hook("off") for _ in range(3)]
        (self.root / "store" / "decisions.jsonl").unlink()
        with_check = [self.run_hook("on") for _ in range(3)]
        self.assertEqual(len(self.shadows()), 1)  # the check did run, and wrote at the third
        for out in without + with_check:
            decision = json.loads(out)["hookSpecificOutput"]
            self.assertEqual(decision["permissionDecision"], "deny")
        self.assertEqual([_masked(o) for o in with_check], [_masked(o) for o in without])

    def shadows(self) -> list[dict]:
        return [r for r in self.rows() if r["outcome"] == "budget-shadow"]


def _masked(text: str) -> str:
    """The refusal id differs per call by design."""
    rid = re.search(r"Refusal id: (\S+?)\.", text).group(1)
    return text.replace(rid, "<rid>")


class Report(GateCase):
    def report(self, *rows: dict, raw: tuple[str, ...] = ()) -> str:
        store = self.root / "store"
        for r in rows:
            decision_row.append(store / "decisions.jsonl", r)
        if raw:
            with (store / "decisions.jsonl").open("a") as fh:
                fh.writelines(line + "\n" for line in raw)
        with contextlib.redirect_stdout(io.StringIO()) as out:
            self.assertEqual(gate_report.main(["--budget"]), 0)
        return out.getvalue()

    # TC5 (AC5)
    def test_budget_report_has_counts_and_no_identifying_field(self) -> None:
        text = self.report(*[row("refused")] * 3, row("budget-shadow", reason="3"), prompt(),
                           *[row("refused-backstop", sid=budget.NO_SESSION)] * 2)
        self.assertIn(f"{KILL}\t{MODE}\t{KLASS}\t1\t3\t1\t0\t0\t3:1", text)
        self.assertIn("runs reaching 3\t1\nbudget-shadow rows\t1\n", text)
        self.assertIn("no-session refusals (not counted as runs)\t2", text)
        for token in (SESSION, decision_row.digest(SESSION), "tuid", "fp"):
            self.assertNotIn(token, text)

    def test_runs_reaching_3_and_shadow_rows_are_two_raw_counts(self) -> None:
        """Sticky-wicket PATCH survivor 2: two runs reach 3 and one shadow row
        was written; both are printed as counted, nothing is matched."""
        text = self.report(*[row("refused")] * 4, prompt(), *[row("refused")] * 3,
                           row("budget-shadow", reason="3"))
        self.assertIn("runs reaching 3\t2\nbudget-shadow rows\t1\n", text)
        self.assertNotIn("unrecorded", text)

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

    def test_the_report_prints_the_run_length_distribution(self) -> None:
        rows = []
        for n in (1, 2, 3):
            rows += [row("refused")] * n + [prompt()]
        self.assertIn(f"{KILL}\t{MODE}\t{KLASS}\t3\t3\t1\t0\t0\t1:1,2:1,3:1", self.report(*rows))

    def test_the_reached_5_and_10_columns_count_long_runs(self) -> None:
        """Reforge pass 1 #3: runs of 3, 5 and 10 fill each threshold column."""
        rows = []
        for n in (3, 5, 10):
            rows += [row("refused")] * n + [prompt()]
        self.assertIn(f"{KILL}\t{MODE}\t{KLASS}\t3\t10\t3\t2\t1\t3:1,5:1,10:1", self.report(*rows))

    def test_an_oversized_prompt_row_does_not_split_the_reported_run(self) -> None:
        """Reforge pass 1 #13: the report and the scan skip the same rows, so
        a run the scan shadowed through an oversized row is recorded."""
        store = self.root / "store"
        for r in (row("refused"), row("refused"),
                  {**prompt(), "pad": "x" * (gate_report.LINE_MAX_BYTES + 5)}, row("refused")):
            end = decision_row.append(store / "decisions.jsonl", r)
        budget.shadow_check(store, SESSION, *A, end=end)
        text = self.report()
        self.assertIn(f"{KILL}\t{MODE}\t{KLASS}\t1\t3\t1\t0\t0\t3:1", text)
        self.assertIn("runs reaching 3\t1\nbudget-shadow rows\t1\n", text)

    def test_malformed_rows_do_not_crash_the_report(self) -> None:
        """Pass 1 #4, pass 2 #7: a list class, a 401-digit ts, a NaN ts."""
        huge = json.dumps({**row("refused"), "ts": 0}).replace('"ts": 0', '"ts": 1' + "0" * 400)
        nan = json.dumps({**row("precheck"), "ts": float("nan")})
        text = self.report(row("refused"), {**row("refused"), "class": ["x"]}, row("refused"),
                           raw=(huge, nan))
        self.assertIn(f"{KILL}\t{MODE}\t{KLASS}\t1\t2", text)

    def test_a_run_straddling_the_window_keeps_its_length(self) -> None:
        old = [{**row("refused"), "ts": 100.0}, {**row("refused"), "ts": 101.0}]
        found = budget.runs([*old, {**row("refused"), "ts": 200.0}], since=150.0)
        self.assertEqual(found["runs"][A], [3])
        ended = budget.runs([*old, {**row("precheck"), "ts": 102.0}], since=150.0)
        self.assertEqual(ended["runs"], {})

    def test_print_budget_counts_a_run_straddling_the_window_whole(self) -> None:
        """Sticky-wicket PATCH survivor 4, through `print_budget`: one run
        straddles the window start and crosses 3 inside it (its shadow row is
        in the window); another crossed 3 before the window and ends inside it
        (its shadow row is not). Both report their full length; the two raw
        counts differ by the out-of-window row."""
        now = time.time()
        cutoff, before = now - 7 * 86400, now - 8 * 86400
        rows = [{**row("refused"), "ts": before}, {**row("refused"), "ts": before + 1},
                {**row("refused"), "ts": now}, {**row("budget-shadow", reason="3"), "ts": now}]
        rows += [{**row("refused", sid="other"), "ts": before + n} for n in range(3)]
        rows += [{**row("budget-shadow", sid="other", reason="3"), "ts": before + 3},
                 {**row("refused", sid="other"), "ts": now}]
        with contextlib.redirect_stdout(io.StringIO()) as out:
            gate_report.print_budget(rows, cutoff, gate_report.Masker())
        text = out.getvalue()
        self.assertIn(f"{KILL}\t{MODE}\t{KLASS}\t2\t4\t2\t0\t0\t3:1,4:1\n", text)
        self.assertIn("runs reaching 3\t2\nbudget-shadow rows\t1\n", text)


if __name__ == "__main__":
    unittest.main()
