#!/usr/bin/env python3
"""The queue reader, and the pass it gives each Stop hook (harmonic-forge#2140)."""
from __future__ import annotations

import builtins
import json
import os
import subprocess
import sys
import tempfile
import unittest
from datetime import datetime, timezone
from pathlib import Path
from unittest import mock

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE))

import operator_queue as oq  # noqa: E402

NOW = 1_800_000_000.0
SESSION = "sess-2140"
LOOP = "proactively find work to do"


def record(operation: str, age: float = 0, now: float = NOW, **extra) -> str:
    stamp = datetime.fromtimestamp(now - age, timezone.utc).isoformat().replace("+00:00", "Z")
    return json.dumps({"type": "queue-operation", "operation": operation,
                       "timestamp": stamp, "sessionId": SESSION, **extra}) + "\n"


class QueueCase(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.tmp = Path(tmp.name)
        self.transcript = self.tmp / "t.jsonl"
        env = mock.patch.dict(os.environ, {oq.STATE_ENV: str(self.tmp / "state"), "LANE": "2"})
        env.start()
        self.addCleanup(env.stop)

    def write(self, *lines: str) -> None:
        with self.transcript.open("a", encoding="utf-8") as handle:
            handle.write("".join(lines))

    def ages(self) -> list[int]:
        return [round(NOW - e.enqueued_at)
                for e in oq.waiting(SESSION, str(self.transcript), NOW)]


class Reader(QueueCase):
    def test_operator_input_is_listed_oldest_first(self):
        self.write(record("enqueue", 40, content="/context"), record("enqueue", 90))
        self.assertEqual(self.ages(), [90, 40])

    def test_min_age_leaves_younger_input_out(self):
        self.write(record("enqueue", 25), record("enqueue", 5, content="/context"))
        old = oq.waiting(SESSION, str(self.transcript), NOW, 20)
        self.assertEqual([round(NOW - e.enqueued_at) for e in old], [25])

    def test_machine_entries_are_not_operator_input(self):
        self.write(record("enqueue", 40, content="<task-notification>\n<task-id>x"),
                   record("enqueue", 40, content="<agent-message from=\"a\">hi"),
                   record("enqueue", 40, content=LOOP))
        self.assertEqual(self.ages(), [])
        self.assertEqual(oq.loop_prompt(), LOOP)

    def test_a_removal_takes_its_match_a_dequeue_the_oldest(self):
        self.write(record("enqueue", 50, content="a"), record("enqueue", 40, content="b"),
                   record("enqueue", 30, content="c"), record("remove", 20, content="b"))
        self.assertEqual(self.ages(), [50, 30])
        self.write(record("dequeue", 10))
        self.assertEqual(self.ages(), [30])
        self.write(record("popAll", 5))
        self.assertEqual(self.ages(), [])

    def test_an_unmatched_removal_takes_the_oldest_entry_without_content(self):
        self.write(record("enqueue", 60, content="a"), record("enqueue", 50),
                   record("enqueue", 40), record("remove", 30, content="typed text"))
        self.assertEqual(self.ages(), [60, 40])

    def test_an_unmatched_removal_never_takes_an_entry_with_other_content(self):
        self.write(record("enqueue", 60, content="a"), record("remove", 30, content="other"))
        self.assertEqual(self.ages(), [60])

    def test_a_second_call_reads_only_what_was_added(self):
        filler = json.dumps({"type": "user", "text": "x" * 1000}) + "\n"
        self.write(*[filler] * 500, record("enqueue", 40))
        self.assertEqual(self.ages(), [40])
        before = self.transcript.stat().st_size
        self.write(record("enqueue", 30, content="/context"))
        added = self.transcript.stat().st_size - before
        read = []
        real_open = builtins.open

        def spy(file, mode="r", *args, **kwargs):
            handle = real_open(file, mode, *args, **kwargs)
            if str(file) != str(self.transcript):
                return handle
            wrapped = mock.MagicMock(wraps=handle)
            wrapped.__enter__.return_value = wrapped
            wrapped.__exit__.side_effect = lambda *a: handle.close()
            wrapped.__iter__.side_effect = lambda: (read.append(len(x)) or x for x in handle)
            return wrapped

        with mock.patch("builtins.open", spy):
            self.assertEqual(self.ages(), [40, 30])
        self.assertEqual(sum(read), added)

    def test_a_replaced_or_shorter_transcript_is_read_from_zero(self):
        self.write(record("enqueue", 40), record("enqueue", 30))
        self.assertEqual(self.ages(), [40, 30])
        self.transcript.write_text(record("enqueue", 10), encoding="utf-8")
        self.assertEqual(self.ages(), [10])
        fresh = self.tmp / "new.jsonl"
        fresh.write_text(record("enqueue", 9) + record("enqueue", 8) * 5, encoding="utf-8")
        os.replace(fresh, self.transcript)
        self.assertEqual(self.ages(), [9, 8, 8, 8, 8, 8])

    def test_an_unfinished_last_line_waits_for_its_end(self):
        line = record("enqueue", 40)
        self.write(line[:30])
        self.assertEqual(self.ages(), [])
        self.write(line[30:])
        self.assertEqual(self.ages(), [40])

    def test_an_unknown_format_reads_as_empty(self):
        good = record("enqueue", 40)
        for name, bad in (("not json", "not json\n"),
                          ("broken record", '{"type":"queue-operation","operation" "enqueue"}\n'),
                          ("unknown operation", record("requeue", 1)),
                          ("no timestamp", '{"type":"queue-operation","operation":"enqueue"}\n'),
                          ("content is a list", record("enqueue", 1, content=["a"]))):
            with self.subTest(name):
                self.transcript.unlink(missing_ok=True)
                self.write(good, bad)
                self.assertEqual(self.ages(), [])
                self.write(good)
                self.assertEqual(self.ages(), [])

    def test_a_missing_file_or_session_reads_as_empty(self):
        self.assertEqual(oq.waiting(SESSION, str(self.tmp / "absent"), NOW), [])
        self.assertEqual(oq.waiting(SESSION, None, NOW), [])
        self.write(record("enqueue", 40))
        self.assertEqual(oq.waiting("", str(self.transcript), NOW), [])
        self.assertEqual(oq.waiting("../x", str(self.transcript), NOW), [])

    def test_a_record_quoted_inside_other_text_is_not_a_queue_record(self):
        self.write(json.dumps({"type": "user", "text": record("enqueue", 40),
                               "quoted": "queue-operation"}) + "\n",
                   record("enqueue", 30))
        self.assertEqual(self.ages(), [30])

    def test_queued_text_is_never_stored(self):
        self.write(record("enqueue", 40, content="private words"))
        self.assertEqual(self.ages(), [40])
        stored = (self.tmp / "state" / f"{SESSION}.json").read_text(encoding="utf-8")
        self.assertNotIn("private words", stored)

    def test_an_ignored_entry_is_never_returned_again(self):
        self.write(record("enqueue", 40), record("enqueue", 30))
        first = oq.waiting(SESSION, str(self.transcript), NOW)[0]
        oq.ignore(SESSION, first.id)
        self.assertEqual(self.ages(), [30])
        text = self.transcript.read_text(encoding="utf-8")
        self.transcript.write_text("", encoding="utf-8")
        self.assertEqual(self.ages(), [])
        self.transcript.write_text(text, encoding="utf-8")
        self.assertEqual(self.ages(), [30])


class StopHooks(QueueCase):
    """AC4: each blocking Stop hook lets a yielding lane's turn end, keeps what
    is owed, and blocks as before once nothing waits."""

    def setUp(self):
        super().setUp()
        self.home = self.tmp / "home"
        tasks = self.home / ".claude" / "tasks" / SESSION
        tasks.mkdir(parents=True)
        (tasks / "1.json").write_text(json.dumps(
            {"id": "1", "subject": "F2140 — half built", "status": "in_progress",
             "metadata": {"owner": "lane2"}}), encoding="utf-8")

    def run_hook(self, script: str, setup: str, lane: str | None = "2") -> str:
        """`script`'s real `main`, after `setup` makes its decision a block."""
        env = {k: v for k, v in os.environ.items() if not k.startswith(("LANE", "CLAUDE"))}
        env.update(HOME=str(self.home), **({"LANE": lane} if lane else {}))
        code = (f"import sys; sys.path.insert(0, {str(HERE)!r}); import {script} as hook\n"
                f"{setup}\nsys.exit(hook.main())")
        payload = {"hook_event_name": "Stop", "session_id": SESSION, "stop_hook_active": False,
                   "transcript_path": str(self.transcript), "last_assistant_message": "Working."}
        proc = subprocess.run([sys.executable, "-c", code], input=json.dumps(payload), env=env,
                              capture_output=True, text=True, timeout=60)
        self.assertEqual(proc.returncode, 0, proc.stderr)
        return proc.stdout.strip()

    BLOCKS = "hook.decide = lambda *a, **k: ('block', 'owed: F2140')"
    HOOKS = {"tasklist_hold": "", "enforce_handoff_owed": BLOCKS, "require_local_times": BLOCKS,
             "require_probed_operator_commands": BLOCKS, "block_batch_stop": BLOCKS}

    def test_each_hook_passes_a_yielding_turn_and_blocks_the_next(self):
        for script, setup in self.HOOKS.items():
            with self.subTest(script):
                self.transcript.write_text("", encoding="utf-8")
                before = self.run_hook(script, setup)
                self.assertEqual(json.loads(before)["decision"], "block")
                self.assertIn("F2140", before)
                self.write(record("enqueue", 1, content="/context"))
                self.assertEqual(self.run_hook(script, setup), "")
                self.write(record("dequeue"))
                self.assertEqual(self.run_hook(script, setup), before)

    def test_without_a_lane_waiting_input_changes_nothing(self):
        self.write(record("enqueue", 40))
        for script, setup in self.HOOKS.items():
            if script == "tasklist_hold":
                continue  # never blocks without LANE
            with self.subTest(script):
                self.assertIn("block", self.run_hook(script, setup, lane=None))

    def test_a_task_notification_does_not_let_a_turn_end(self):
        self.write(record("enqueue", 40, content="<task-notification>"))
        self.assertIn("F2140", self.run_hook("tasklist_hold", ""))


if __name__ == "__main__":
    unittest.main()
