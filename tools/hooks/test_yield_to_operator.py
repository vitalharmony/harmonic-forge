#!/usr/bin/env python3
"""The PostToolBatch yield hook (harmonic-forge#2140)."""
from __future__ import annotations

import json
import os
import subprocess
import sys
import time
import unittest
from pathlib import Path
from unittest import mock

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE))

import operator_queue as oq  # noqa: E402
import yield_to_operator as hook  # noqa: E402
from test_operator_queue import LOOP, NOW, SESSION, QueueCase, record  # noqa: E402


class Yield(QueueCase):
    def payload(self, *tools: str, **extra) -> dict:
        return {"hook_event_name": "PostToolBatch", "session_id": SESSION,
                "transcript_path": str(self.transcript),
                "tool_calls": [{"tool_name": t} for t in tools or ("Bash",)], **extra}

    def run_batch(self, *tools: str, now: float = NOW, **extra) -> dict | None:
        return hook.decide(self.payload(*tools, **extra), now)

    def told(self, output: dict | None) -> bool:
        return bool(output) and "additionalContext" in output.get("hookSpecificOutput", {})

    def test_input_older_than_the_threshold_gets_the_instruction(self):
        self.write(record("enqueue", 25, content="/context"))
        output = self.run_batch()
        self.assertEqual(output["hookSpecificOutput"]["hookEventName"], "PostToolBatch")
        text = output["hookSpecificOutput"]["additionalContext"]
        self.assertIn("waiting 25 s", text)
        for part in ("ScheduleWakeup", f"`{LOOP}`", "delaySeconds 60", "TaskUpdate", "end the turn"):
            self.assertIn(part, text)

    def test_younger_input_an_empty_queue_and_no_lane_get_nothing(self):
        self.write(record("enqueue", 5))
        self.assertIsNone(self.run_batch())
        self.assertIsNotNone(self.run_batch(now=NOW + 16))
        with mock.patch.dict(os.environ):
            del os.environ["LANE"]
            self.assertIsNone(self.run_batch(now=NOW + 16))
        self.write(record("dequeue"))
        self.assertIsNone(self.run_batch(now=NOW + 16))

    def test_a_subagents_batch_gets_nothing_and_is_not_counted(self):
        self.write(record("enqueue", 25))
        for _ in range(8):
            self.assertIsNone(self.run_batch(agent_id="a1"))
        self.assertTrue(self.told(self.run_batch()))
        self.assertTrue(self.told(self.run_batch()))

    def test_the_fifth_further_batch_ends_the_turn_once(self):
        self.write(record("enqueue", 25))
        for batch in range(5):  # the first instruction and four more
            with self.subTest(batch=batch):
                self.assertTrue(self.told(self.run_batch()))
        output = self.run_batch()
        self.assertIs(output["continue"], False)
        self.assertIn("Operator input waited", output["stopReason"])
        self.assertEqual(oq.waiting(SESSION, str(self.transcript), NOW), [])
        self.assertIsNone(self.run_batch())

    def test_the_calls_the_instruction_asks_for_do_not_count(self):
        self.write(record("enqueue", 25))
        self.assertTrue(self.told(self.run_batch()))
        for _ in range(10):
            self.assertTrue(self.told(self.run_batch("TaskUpdate", "ScheduleWakeup")))
        for _ in range(4):
            self.assertTrue(self.told(self.run_batch("TaskUpdate", "Bash")))
        self.assertIs(self.run_batch()["continue"], False)

    def test_new_input_after_the_old_leaves_starts_its_own_count(self):
        self.write(record("enqueue", 25, content="/context"))
        for _ in range(4):
            self.run_batch()
        self.write(record("remove", content="/context"), record("enqueue", 21, content="!ls"))
        for _ in range(5):
            self.assertTrue(self.told(self.run_batch()))
        self.assertIs(self.run_batch()["continue"], False)

    def test_an_unsaved_count_or_ignore_never_ends_the_turn(self):
        self.write(record("enqueue", 25))
        for _ in range(5):
            self.run_batch()
        for name in ("ignore", "count_batch"):
            with self.subTest(name), mock.patch.object(oq, name, side_effect=OSError):
                self.assertTrue(self.told(self.run_batch()))

    def test_the_script_prints_the_instruction_and_survives_bad_input(self):
        def run(text: str) -> str:
            proc = subprocess.run([sys.executable, str(HERE / "yield_to_operator.py")], input=text,
                                  capture_output=True, text=True, timeout=60)
            self.assertEqual(proc.returncode, 0, proc.stderr)
            return proc.stdout

        self.write(record("enqueue", 25, now=time.time()))
        self.assertTrue(self.told(json.loads(run(json.dumps(self.payload())))))
        self.assertEqual(run("not json"), "")
        self.assertEqual(run("[]"), "")
        self.assertEqual(run(json.dumps(self.payload() | {"transcript_path": "/absent"})), "")
        self.write("not a record\n")
        self.assertEqual(run(json.dumps(self.payload())), "")


if __name__ == "__main__":
    unittest.main()
