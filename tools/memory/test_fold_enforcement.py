"""A fold owed for a repeated, promoted rule records only with an open issue
named for its most common kind that no hook caught (harmonic-forge#2171), or
with the count that shows no gate is worth building (harmonic-forge#2338).

Every test uses a temp store, repo and marker. `RealReader` runs the real issue
reader against a stand-in `gh`; the others use a stand-in reader.
"""
from __future__ import annotations

import io
import json
import os
import sys
import unittest
from contextlib import redirect_stderr, redirect_stdout
from datetime import timedelta
from pathlib import Path
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parent))

import fold_due
import fold_enforcement
import test_fold_due

RULE = "R-0419"
REAL_READ = fold_enforcement._read_issue


def failure(rule: str = RULE, tool: str | None = "bash-string", cls: str | None = "shell", **more) -> dict:
    return {"rule_ref": rule, "tool": tool, "class": cls, **more}


class Base(test_fold_due.Base):
    def setUp(self) -> None:
        super().setUp()
        for patch in (mock.patch.object(fold_enforcement, "promoted_rules", return_value={RULE, "R-0039"}),
                      mock.patch.object(fold_enforcement, "_read_issue", self.read_issue)):
            patch.start()
            self.addCleanup(patch.stop)
        self.verdict, self.reads = ("open", "open"), []
        self.record(test_fold_due.NOW - timedelta(days=1))
        self.before = self.marker.read_bytes()

    def read_issue(self, repo: str, number: int) -> tuple[str, str]:
        self.reads.append((repo, number))
        return self.verdict

    def log(self, *records: dict) -> None:
        (self.store / "protocol-failures.jsonl").write_text("".join(json.dumps(r) + "\n" for r in records))

    def run_it(self, *args: str) -> tuple[int, str]:
        out = io.StringIO()
        with redirect_stdout(out), redirect_stderr(out):
            code = fold_due.main(["--store", str(self.store), "--repo", str(self.repo),
                                  "--marker", str(self.marker), *args])
        return code, out.getvalue()

    def refused(self, *args: str) -> str:
        code, out = self.run_it("--record", *args)
        self.assertEqual(code, 1, out)
        self.assertEqual(self.marker.read_bytes(), self.before)
        return out

    def records(self, *args: str) -> None:
        code, out = self.run_it("--record", *args)
        self.assertEqual(code, 0, out)
        self.assertNotEqual(self.marker.read_bytes(), self.before)


class Refuses(Base):
    def test_no_issue_named(self) -> None:
        self.log(failure(), failure())
        out = self.refused()
        self.assertIn(f"{RULE} failed again; its most common kind that no hook caught is "
                      "bash-string/shell, 2 times", out)
        self.assertIn("--enforcement bash-string/shell=<KEY>", out)
        self.assertIn("--no-gate 'bash-string/shell=<", out)
        self.assertEqual(self.reads, [])

    def test_an_issue_that_is_not_open(self) -> None:
        self.log(failure(), failure())
        for verdict in ("closed", "unreadable", "missing", "pr"):
            with self.subTest(verdict=verdict):
                self.verdict = (verdict, "detail")
                self.assertIn(verdict, self.refused("--enforcement", "bash-string/shell=F1234"))

    def test_an_issue_for_another_kind(self) -> None:
        self.log(failure(), failure())
        for given in ("preclose_check/args=F1234", "shell=F1234", "F1234"):
            with self.subTest(given=given):
                self.assertIn("does not name that kind", self.refused("--enforcement", given))
        self.assertEqual(self.reads, [])

    def test_a_name_that_is_no_issue_key(self) -> None:
        self.log(failure(), failure())
        for key in ("", "1234", "Z9"):
            with self.subTest(key=key):
                self.assertIn("not an issue key", self.refused("--enforcement", f"bash-string/shell={key}"))

    def test_an_unreadable_registry(self) -> None:
        self.log(failure(), failure())
        fold_enforcement.promoted_rules.side_effect = OSError("boom")
        self.assertIn("boom", self.refused())

    def test_an_unreadable_log(self) -> None:
        log = self.store / "protocol-failures.jsonl"
        log.unlink(missing_ok=True)
        log.mkdir()  # reading it raises for every user, root included
        self.assertIn("IsADirectoryError", self.refused())


class Records(Base):
    def test_an_open_issue_for_the_top_kind(self) -> None:
        self.log(failure(), failure())
        self.records("--enforcement", "bash-string/shell=F1234")
        self.assertEqual(self.reads, [("vitalharmony/harmonic-forge", 1234)])

    def test_a_rule_outside_the_registry(self) -> None:
        self.log(failure("R-9999"), failure("R-9999"))
        self.records()

    def test_no_rule_failed_again_with_an_unreadable_registry(self) -> None:
        self.log(failure())
        fold_enforcement.promoted_rules.side_effect = OSError("boom")
        self.records()

    def test_no_kind_qualifies(self) -> None:
        for name, rows in {
            "one of each kind": [failure(), failure(cls="args")],
            "no tool": [failure(tool=None), failure(tool=None)],
            "no class": [failure(cls=""), failure(cls="")],
            "reasoning": [failure(tool="none", cls="other:reasoning")] * 2,
            "no rule": [failure(""), failure("")],
        }.items():
            with self.subTest(name):
                self.marker.write_bytes(self.before)
                self.log(*rows)
                self.records()

    def test_failures_before_the_last_fold(self) -> None:
        self.log(failure(), failure())
        self.record(test_fold_due.NOW)
        self.before = b""
        self.records()

    def test_no_marker_or_a_replaced_log(self) -> None:
        self.log(failure(), failure())
        self.marker.unlink()
        self.records()
        self.log(*[failure(cls="args")] * 4)  # another log, with a repeat past the marker's offset
        self.before = b""
        self.records()

    def test_a_failure_logged_during_the_issue_read_counts_next_time(self) -> None:
        self.log(failure(), failure())

        def read(repo: str, number: int) -> tuple[str, str]:
            self.log(failure(), failure(), failure(), failure())
            return "open", "open"

        with mock.patch.object(fold_enforcement, "_read_issue", read):
            self.records("--enforcement", "bash-string/shell=F1234")
        self.assertEqual(fold_due.read_marker(self.marker)["failures_offset"], 2)
        self.assertEqual(self.run_it("--record")[0], 1)


class NoGate(Base):
    """A count that shows the gate is not worth building (harmonic-forge#2338)."""

    REASON = "bash-string/shell=13 of 120 failures (x=y) could be seen"

    def test_a_counted_reason_records_and_is_printed(self) -> None:
        self.log(failure(), failure())
        code, out = self.run_it("--record", "--no-gate", self.REASON)
        self.assertEqual(code, 0, out)
        self.assertNotEqual(self.marker.read_bytes(), self.before)
        self.assertIn(f"no gate: {self.REASON}\n", out)
        self.assertEqual(self.reads, [])

    def test_another_kind(self) -> None:
        self.log(failure(), failure())
        for given in ("bash-string/args=13 of 120", "shell=13 of 120", "13 of 120", ""):
            with self.subTest(given=given):
                self.assertIn("does not name that kind", self.refused("--no-gate", given))

    def test_a_reason_without_a_count(self) -> None:
        self.log(failure(), failure())
        for reason in ("", "  ", "rarely seen"):
            with self.subTest(reason=reason):
                self.assertIn("must give the count", self.refused("--no-gate", f"bash-string/shell={reason}"))

    def test_an_answer_when_no_kind_is_asked_about(self) -> None:
        for name, rows in {"no failure": [], "one failure": [failure()],
                           "no kind qualifies": [failure(), failure(cls="args")]}.items():
            with self.subTest(name):
                self.log(*rows)
                self.assertIn("did not ask", self.refused("--no-gate", self.REASON))
        self.marker.unlink()
        code, out = self.run_it("--record", "--no-gate", self.REASON)
        self.assertEqual((code, self.marker.exists()), (1, False), out)

    def test_a_reason_that_cannot_be_printed_records_nothing(self) -> None:
        self.log(failure(), failure())
        err = io.StringIO()
        with redirect_stdout(io.TextIOWrapper(io.BytesIO(), encoding="ascii")), redirect_stderr(err):
            code = fold_due.main(["--store", str(self.store), "--repo", str(self.repo), "--marker", str(self.marker),
                                  "--record", "--no-gate", f"{self.REASON} \u2014 rare"])
        self.assertEqual((code, self.marker.read_bytes()), (1, self.before))
        self.assertIn("not recorded: UnicodeEncodeError", err.getvalue())

    def test_both_answers_at_once(self) -> None:
        self.log(failure(), failure())
        with self.assertRaises(SystemExit) as stopped:
            self.run_it("--record", "--no-gate", self.REASON, "--enforcement", "bash-string/shell=F1234")
        self.assertEqual(stopped.exception.code, 2)
        self.assertEqual(self.marker.read_bytes(), self.before)

    def test_the_same_kind_is_asked_about_after_two_more(self) -> None:
        self.log(failure(), failure())
        self.records("--no-gate", self.REASON)
        self.before = self.marker.read_bytes()
        self.log(*[failure()] * 4)
        self.assertIn("bash-string/shell, 2 times", self.refused())


class HookCaught(Base):
    """A failure a hook caught asks for no new gate (harmonic-forge#2198)."""

    def test_two_a_hook_caught_record_with_no_issue(self) -> None:
        self.log(*[failure(caught_by="hook")] * 2)
        self.records()

    def test_two_caught_any_other_way_need_an_issue(self) -> None:
        for more in ({"caught_by": v} for v in ("gate", "self", "self_late", "operator",
                                                "another_lane", None)):
            with self.subTest(more):
                self.log(*[failure(**more)] * 2)
                self.assertIn("bash-string/shell, 2 times", self.refused())
        self.log(failure(), failure())  # no such key at all
        self.assertIn("bash-string/shell, 2 times", self.refused())

    def test_a_smaller_kind_no_hook_caught_is_the_one_named(self) -> None:
        self.log(*[failure(caught_by="hook")] * 3, *[failure(cls="args", caught_by="self")] * 2)
        self.assertIn("bash-string/args, 2 times", self.refused())

    def test_an_event_with_one_record_no_hook_caught_counts_once(self) -> None:
        split = [failure(session="s", event="e", caught_by=by) for by in ("hook", "operator")]
        self.log(*split, failure(caught_by="operator"))
        self.assertIn("bash-string/shell, 2 times", self.refused())


class Race(Base):
    def test_a_fold_recorded_during_the_issue_read_is_kept(self) -> None:
        self.log(failure(), failure())

        def read(repo, number):
            self.log(*[failure()] * 4)
            self.record(test_fold_due.NOW)
            self.before = self.marker.read_bytes()
            return "open", "open"

        with mock.patch.object(fold_enforcement, "_read_issue", read):
            self.assertIn("another session", self.refused("--enforcement", "bash-string/shell=F1234"))
        self.records()

    def test_a_fold_recorded_during_the_log_read_is_kept(self) -> None:
        self.log(failure(), failure())
        real = fold_due._read_failure_log

        def read(store):
            lines = real(store)
            self.log(*[failure()] * 4)
            with mock.patch.object(fold_due, "_read_failure_log", real):
                self.record(test_fold_due.NOW)
            self.before = self.marker.read_bytes()
            return lines

        with mock.patch.object(fold_due, "_read_failure_log", read):
            self.assertIn("another session", self.refused("--enforcement", "bash-string/shell=F1234"))


class RealReader(Base):
    def setUp(self) -> None:
        super().setUp()
        bin_ = self.store.parent / "bin"
        bin_.mkdir()
        self.calls, self.answer = bin_ / "calls", bin_ / "answer"
        gh = bin_ / "gh"
        gh.write_text(f'#!/bin/sh\necho "$*" >> "{self.calls}"\ncat "{self.answer}"\n')
        gh.chmod(0o755)
        for patch in (mock.patch.object(fold_enforcement, "_read_issue", REAL_READ),
                      mock.patch.dict(os.environ, {"PATH": f"{bin_}{os.pathsep}{os.environ['PATH']}"})):
            patch.start()
            self.addCleanup(patch.stop)
        self.log(failure(), failure())

    def say(self, state: str) -> None:
        self.answer.write_text(json.dumps({
            "state": state, "login": "vitalharmony", "is_pr": False,
            "repository_url": "https://api.github.com/repos/vitalharmony/harmonic-forge"}))

    def test_closed_refuses_and_open_records(self) -> None:
        self.say("closed")
        self.assertIn("closed", self.refused("--enforcement", "bash-string/shell=F1234"))
        self.say("open")
        self.records("--enforcement", "bash-string/shell=F1234")
        self.assertIn("repos/vitalharmony/harmonic-forge/issues/1234 ", self.calls.read_text())

    def test_the_check_reads_no_issue(self) -> None:
        self.say("open")
        self.assertEqual(self.run_it("--enforcement", "bash-string/shell=F1234")[0], 0)
        self.assertFalse(self.calls.exists())


class TopKind(Base):
    def top(self, *records: dict):
        return fold_enforcement.required(fold_due.failure_events([json.dumps(r) for r in records], 0),
                                         {RULE, "R-0039"})

    def test_one_event_counts_once_per_kind(self) -> None:
        split = [failure(session="s", event="e")] * 5
        self.assertIsNone(self.top(*split))
        self.assertIsNone(self.top(*split, failure(cls="args")))
        self.assertEqual(self.top(*split, failure()), (RULE, "bash-string", "shell", 2))

    def test_the_largest_over_every_rule(self) -> None:
        rows = [failure()] * 2 + [failure("R-0039", "l1_post", "body")] * 3
        self.assertEqual(self.top(*rows), ("R-0039", "l1_post", "body", 3))

    def test_the_same_kind_under_two_rules_is_two_groups(self) -> None:
        self.assertEqual(self.top(*[failure()] * 2, *[failure("R-0039")] * 2, *[failure(cls="args")] * 3),
                         (RULE, "bash-string", "args", 3))

    def test_a_tie_takes_the_name_that_sorts_first(self) -> None:
        self.assertEqual(self.top(*[failure(cls="shell")] * 2, *[failure(cls="args")] * 2).cls, "args")

    def test_a_reasoning_error_never_hides_a_smaller_kind(self) -> None:
        rows = [failure(tool="none", cls="other:reasoning")] * 5 + [failure()] * 2
        self.assertEqual(self.top(*rows).name, "bash-string/shell")


class Check(Base):
    def test_the_check_does_not_need_the_module(self) -> None:
        self.log(failure(), failure())
        with mock.patch.dict(sys.modules, {"fold_enforcement": None}):  # an import of it raises
            code, out = self.run_it()
        self.assertEqual(code, 0, out)
        self.assertIn(f"memory-fold owed: {RULE} failed again", out)


class Live(unittest.TestCase):
    def test_the_real_registry_holds_the_rule(self) -> None:
        self.assertIn(RULE, fold_enforcement.promoted_rules())


if __name__ == "__main__":
    unittest.main()
