#!/usr/bin/env python3
"""The idle-tick task-list check and the Stop hold it feeds (harmonic-forge#2141).

`gh` is a stub on PATH that answers from `gh.json` and logs each call, so the
hook's own subprocess calls run for real and nothing reaches GitHub.
"""
from __future__ import annotations

import io
import json
import os
import sys
import time
import unittest
from contextlib import redirect_stderr, redirect_stdout
from datetime import datetime, timezone
from pathlib import Path
from unittest import mock

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE))

import reconcile_tasklist as hook  # noqa: E402
import tasklist_hold as hold  # noqa: E402
import tasklist_owed as owed  # noqa: E402
from test_operator_queue import LOOP, NOW, SESSION, QueueCase, record  # noqa: E402

FORGE = "repos/vitalharmony/harmonic-forge/issues"
STUB = """#!{python}
import json, sys, time
from pathlib import Path
here = Path(__file__).resolve().parent
path = sys.argv[2]
with open(here / "calls.log", "a") as log:
    log.write(path + "\\n")
answer = json.loads((here / "gh.json").read_text()).get(path.split("?")[0])
if answer is None:
    sys.exit("HTTP 502")
time.sleep(answer.get("sleep", 0))
print(answer["out"])
"""


def iso(epoch: float) -> str:
    return datetime.fromtimestamp(epoch, timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def post(lane: str, kind: str, at: float) -> dict:
    return {"created_at": iso(at),
            "body": f"## Post\n\n<!-- l1-post v1; kind={kind}; posted-by={lane} -->"}


class Case(QueueCase):
    def setUp(self):
        super().setUp()
        for name, sub in (("OWED_DIR", "owed"), ("TASKS_DIR", "tasks")):
            patcher = mock.patch.object(owed, name, self.tmp / sub)
            patcher.start()
            self.addCleanup(patcher.stop)
        self.tasks = self.tmp / "tasks" / SESSION
        self.tasks.mkdir(parents=True)
        self.bin = self.tmp / "bin"
        self.bin.mkdir()
        (self.bin / "gh").write_text(STUB.format(python=sys.executable))
        (self.bin / "gh").chmod(0o755)
        self.answers: dict[str, dict] = {}
        self.answer({})
        env = mock.patch.dict(os.environ, {"PATH": f"{self.bin}:{os.environ['PATH']}"})
        env.start()
        self.addCleanup(env.stop)
        os.environ.pop(owed.SHARED_LIST_ENV, None)

    def answer(self, more: dict) -> None:
        self.answers.update(more)
        (self.bin / "gh.json").write_text(json.dumps(self.answers))

    def issue(self, number: int, state: str = "open", updated: float = NOW - 9000, **extra) -> None:
        self.answer({f"{FORGE}/{number}": {"out": f"{state}\t{iso(updated)}", **extra}})

    def comments(self, number: int, *posts: dict, **extra) -> None:
        self.answer({f"{FORGE}/{number}/comments": {"out": json.dumps(posts), **extra}})

    def entry(self, task_id: int, subject: str, status: str = "pending",
              written: float = NOW - 5000, session: str = SESSION, owner: str = "lane1") -> Path:
        path = self.tmp / "tasks" / session / f"{task_id}.json"
        path.parent.mkdir(exist_ok=True)
        path.write_text(json.dumps({"id": str(task_id), "subject": subject, "status": status,
                                    "metadata": {"owner": owner}}))
        os.utime(path, (written, written))
        return path

    def calls(self) -> list[str]:
        log = self.bin / "calls.log"
        return log.read_text().split() if log.exists() else []

    def payload(self, **extra) -> dict:
        return {"hook_event_name": "UserPromptSubmit", "session_id": SESSION, "prompt": LOOP,
                "transcript_path": str(self.transcript), **extra}

    def tick(self, **extra) -> list[str]:
        self.err = io.StringIO()
        with redirect_stderr(self.err):
            return hook.findings(self.payload(**extra), NOW)

    def stop(self) -> tuple[str, str]:
        return hold.stop_decide({"hook_event_name": "Stop", "session_id": SESSION,
                                 "transcript_path": str(self.transcript)})

    def rewrite(self, task_id: int, subject: str) -> None:
        """A successful TaskUpdate: the file is written, then PostToolUse runs."""
        self.entry(task_id, subject, written=time.time() + 1)
        hold.posttooluse_decide({"tool_name": "TaskUpdate", "session_id": SESSION,
                                 "tool_input": {"taskId": str(task_id), "subject": subject}})

    def one_of_each(self) -> None:
        self.entry(1, "F11 — L2D posted · waiting on Lane 1 review")
        self.issue(11, "closed")
        self.entry(2, "F12 — closed", "completed")
        self.entry(3, "F13 — L2D posted · waiting on Lane 1 review")
        self.issue(13, updated=NOW - 100)


class Findings(Case):
    def test_each_fault_is_named_once_in_every_lane(self):
        """AC1. The poster is another lane for each session lane."""
        self.one_of_each()
        for lane, poster in (("1", "LANE2"), ("2", "LANE3"), ("3", "LANE1")):
            with self.subTest(lane=lane), mock.patch.dict(os.environ, {"LANE": lane}):
                self.comments(13, post(poster, "completion", NOW - 100))
                closed = [ln for ln in self.tick() if ln.startswith("F11 ")]
                lines = self.tick()
                self.assertEqual(len(lines), 3, lines)
                self.assertTrue(all("\n" not in ln for ln in lines))
                self.assertIn('rewrite its subject to "F11 — closed"', closed[0])
                self.assertIn("then complete it, then delete it", closed[0])
                self.assertIn("taskId 2, status deleted", lines[0])
                self.assertTrue(lines[2].startswith("F13 — another lane posted `completion`"))

    def test_this_lanes_own_or_an_older_or_an_unclassified_post_is_no_finding(self):
        self.entry(3, "F13 — x", written=NOW - 500)
        self.issue(13, updated=NOW - 100)
        self.comments(13, post("LANE2", "completion", NOW - 100),
                      post("LANE1", "rework", NOW - 600),
                      {"created_at": iso(NOW - 100), "body": "a person's remark"})
        self.assertEqual(self.tick(), [])
        self.assertEqual(owed.markers(SESSION), [])

    def test_the_newest_other_lane_post_is_the_one_named(self):
        self.entry(3, "F13 — x")
        self.issue(13, updated=NOW - 100)
        self.comments(13, post("LANE1", "rework", NOW - 200), post("LANE3", "gate-result", NOW - 100),
                      post("LANE1", "ready-for-l3", NOW - 300))
        self.assertIn("`gate-result`", self.tick()[0])

    def test_a_clean_list_prints_and_records_nothing(self):
        """AC3."""
        self.entry(1, "F11 — x")
        self.entry(2, "a step with no key")
        self.issue(11)
        self.assertEqual(self.tick(), [])
        self.assertEqual(self.calls(), [f"{FORGE}/11"])
        self.assertFalse((self.tmp / "owed").exists())

    def test_another_prompt_or_no_lane_does_nothing(self):
        """AC4."""
        self.one_of_each()
        for prompt in ("go", f"{LOOP} now", f"/loop {LOOP}", None):
            self.assertEqual(self.tick(prompt=prompt), [])
        with mock.patch.dict(os.environ, {"LANE": ""}):
            self.assertEqual(self.tick(), [])
        with mock.patch.dict(os.environ, {owed.SHARED_LIST_ENV: "team"}):
            self.assertEqual(self.tick(), [])
        self.assertEqual(self.calls(), [])
        self.assertFalse((self.tmp / "owed").exists())

    def test_waiting_operator_input_leaves_it_to_the_next_tick(self):
        """AC5."""
        self.one_of_each()
        self.write(record("enqueue", 25, content="/context"))
        self.assertEqual(self.tick(), [])
        self.assertEqual(self.calls(), [])
        self.assertFalse((self.tmp / "owed").exists())
        self.write(record("remove", 1, content="/context"))
        self.assertTrue(self.tick())

    def test_the_loop_prompts_own_fresh_record_does_not_stop_the_check(self):
        self.entry(2, "done", "completed")
        self.write(record("enqueue", 1))
        self.assertEqual(len(self.tick()), 1)

    def test_other_accounts_and_other_sessions_are_never_read(self):
        """AC6."""
        for i, prefix in enumerate("KYDP"):
            self.entry(i, f"{prefix}7 — x")
        self.entry(9, "F99 — another session's", session="sess-other")
        self.entry(10, "done", "completed", session="sess-other")
        self.assertEqual(self.tick(), [])
        self.assertEqual(self.calls(), [])
        self.assertEqual(self.err.getvalue(), "")

    def test_a_failed_read_is_one_stderr_line_and_no_finding(self):
        """AC7."""
        self.entry(1, "F11 — x")  # no answer: exit 1
        self.entry(3, "F13 — x")
        self.issue(13, updated=NOW - 100)  # its comments fail
        self.assertEqual(self.tick(), [])
        self.assertEqual(owed.markers(SESSION), [])
        notes = self.err.getvalue().splitlines()
        self.assertEqual(len(notes), 2, notes)
        self.assertTrue(any("F13: comments: exit 1 HTTP 502" in n for n in notes), notes)

    def test_a_read_past_the_deadline_is_no_finding_and_the_rest_stand(self):
        """AC7. Both reads of a key, and a key never started, share one deadline."""
        self.entry(1, "F11 — x")
        self.issue(11, "closed", sleep=5)
        self.entry(2, "done", "completed")
        self.entry(3, "F13 — x")
        self.issue(13, updated=NOW - 100)
        self.comments(13, post("LANE1", "rework", NOW - 100), sleep=5)
        self.entry(4, "F14 — x")
        self.issue(14, "closed")
        start = time.monotonic()
        with mock.patch.object(hook, "DEADLINE_SECONDS", 1):
            lines = self.tick()
        self.assertLess(time.monotonic() - start, 4)
        self.assertEqual([ln.split(" ")[0] for ln in lines], ["done", "F14"])
        self.assertEqual([m["key"] for m in owed.markers(SESSION)], ["F14"])
        with mock.patch.object(hook, "DEADLINE_SECONDS", 0):
            self.assertEqual(len(self.tick()), 1)
        with self.assertRaisesRegex(RuntimeError, "not read within"):
            hook._left(time.monotonic())

    def test_reads_run_eight_at_a_time(self):
        for number in range(20, 36):
            self.entry(number, f"F{number} — x")
            self.issue(number, sleep=0.3)
        start = time.monotonic()
        self.assertEqual(self.tick(), [])
        self.assertLess(time.monotonic() - start, 2.4)  # 16 reads one by one take 4.8 s
        self.assertEqual(len(self.calls()), 16)
        self.assertEqual(hook.PARALLEL_READS, 8)

    def test_one_read_when_unchanged_and_two_when_changed(self):
        """AC9. Two entries for one key are one read, against the newer entry."""
        self.entry(1, "F11 — step 1", written=NOW - 5000)
        self.entry(2, "F11 — step 2", written=NOW - 50)
        self.issue(11, updated=NOW - 100)
        self.tick()
        self.assertEqual(self.calls(), [f"{FORGE}/11"])
        self.entry(2, "F11 — step 2", written=NOW - 200)
        self.comments(11)
        self.tick()
        self.assertEqual(self.calls()[1:], [
            f"{FORGE}/11", f"{FORGE}/11/comments?since={iso(NOW - 200)}&per_page=100"])


class Hold(Case):
    def test_stop_names_each_finding_until_it_is_fixed(self):
        """AC2."""
        self.one_of_each()
        self.comments(13, post("LANE1", "rework", NOW - 100))
        self.tick()
        verdict, reason = self.stop()
        self.assertEqual(verdict, "block")
        for part in ("F11: after `issue closed`", "F13: after `other-lane:rework`",
                     "F12 — closed: completed and still on the list, delete it"):
            self.assertEqual(reason.count(part), 1, reason)
        self.rewrite(1, "F11 — closed")
        self.rewrite(3, "F13 — rework read · waiting on CI")
        verdict, reason = self.stop()
        self.assertEqual(verdict, "block")
        self.assertNotIn("F11", reason)
        self.assertNotIn("F13", reason)
        self.assertIn("F12 — closed: completed and still on the list, delete it", reason)
        (self.tasks / "2.json").unlink()
        self.assertEqual(self.stop(), ("allow", ""))
        self.assertEqual(owed.completed_markers(SESSION), [])

    def test_a_rewritten_subject_does_not_clear_a_completed_entry(self):
        self.entry(2, "F12 — closed", "completed")
        self.tick()
        self.entry(2, "F12 — closed (abc)", "completed", written=time.time() + 1)
        hold.posttooluse_decide({"tool_name": "TaskUpdate", "session_id": SESSION,
                                 "tool_input": {"taskId": "2", "subject": "F12 — closed (abc)"}})
        self.assertEqual(self.stop()[0], "block")

    def test_a_completed_marker_is_not_a_keys_marker(self):
        """It must not deny a PARK of another entry on the same issue."""
        self.entry(2, "F12 — closed", "completed")
        self.tick()
        self.assertEqual(owed.markers(SESSION), [])
        self.assertEqual([m["task"] for m in owed.completed_markers(SESSION)], ["2"])

    def test_a_marker_needs_a_plain_task_id_and_never_reaches_the_real_store(self):
        self.assertFalse(owed.record_completed(SESSION, "../../x"))
        self.assertFalse(owed.record_completed("", "2"))
        real = self.tmp / "real"
        with mock.patch.object(owed, "OWED_DIR", real), mock.patch.object(owed, "REAL_OWED_DIR", real):
            self.assertFalse(owed.record_completed(SESSION, "2"))
        self.assertFalse(real.exists())

    def test_a_reopened_entry_is_not_told_to_be_deleted(self):
        self.entry(2, "F12 — x", "completed")
        self.tick()
        self.entry(2, "F12 — x")
        self.assertEqual(self.stop(), ("allow", ""))
        self.assertEqual(owed.completed_markers(SESSION), [])

    def test_a_yielding_turn_and_an_unreadable_list_keep_the_marker(self):
        path = self.entry(2, "done", "completed")
        self.tick()
        path.unlink()
        self.write(record("enqueue", 5, now=time.time(), content="/context"))
        self.assertEqual(self.stop(), ("allow", ""))
        self.assertEqual(len(owed.completed_markers(SESSION)), 1)
        self.write(record("remove", 1, now=time.time(), content="/context"))
        (self.tasks / "bad.json").write_text("{")
        with redirect_stderr(io.StringIO()):
            self.stop()
        self.assertEqual(len(owed.completed_markers(SESSION)), 1)
        (self.tasks / "bad.json").unlink()
        self.stop()
        self.assertEqual(owed.completed_markers(SESSION), [])

    def test_a_second_stop_in_one_chain_passes_and_the_next_turn_blocks(self):
        self.entry(2, "done", "completed")
        self.tick()

        def run(**extra) -> str:
            out = io.StringIO()
            body = {"hook_event_name": "Stop", "session_id": SESSION, **extra}
            with mock.patch.object(sys, "stdin", io.StringIO(json.dumps(body))), redirect_stdout(out):
                self.assertEqual(hold.main(), 0)
            return out.getvalue()
        self.assertIn('"block"', run())
        self.assertEqual(run(stop_hook_active=True), "")
        self.assertIn('"block"', run())

    def test_an_open_issues_last_entry_still_stays(self):
        """AC8, with a finding recorded for it."""
        self.entry(3, "F13 — x")
        self.issue(13, updated=NOW - 100)
        self.comments(13, post("LANE1", "rework", NOW - 100))
        self.assertEqual(len(self.tick()), 1)
        for status in ("completed", "deleted"):
            verdict, reason = hold.pretooluse_decide(
                {"tool_name": "TaskUpdate", "session_id": SESSION,
                 "tool_input": {"taskId": "3", "status": status}})
            self.assertEqual(verdict, "deny")
            self.assertIn("still open", reason)


class Process(Case):
    def run_hook(self, stdin: str) -> str:
        out = io.StringIO()
        with mock.patch.object(sys, "stdin", io.StringIO(stdin)), redirect_stdout(out), \
                redirect_stderr(io.StringIO()):
            self.assertEqual(hook.main(), 0)
        return out.getvalue()

    def test_findings_reach_the_turn_as_context_one_line_each(self):
        self.one_of_each()
        self.comments(13, post("LANE1", "rework", NOW - 100))
        output = json.loads(self.run_hook(json.dumps(self.payload())))["hookSpecificOutput"]
        self.assertEqual(output["hookEventName"], "UserPromptSubmit")
        lines = output["additionalContext"].splitlines()
        self.assertEqual(len(lines), 3)
        self.assertTrue(all(ln.startswith("Task list (harmonic-forge#2141): ") for ln in lines))

    def test_nothing_to_say_and_bad_input_print_nothing(self):
        for stdin in (json.dumps(self.payload()), "not json", "[]"):
            self.assertEqual(self.run_hook(stdin), "")

    def test_an_unreadable_task_list_prints_nothing(self):
        (self.tasks / "bad.json").write_text("{")
        self.assertEqual(self.run_hook(json.dumps(self.payload())), "")


if __name__ == "__main__":
    unittest.main()
