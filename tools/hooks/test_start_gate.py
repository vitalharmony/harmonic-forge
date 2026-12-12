#!/usr/bin/env python3
"""Tests for the start gate (harmonic-forge#1835). The test names are binding
for the handoff's kill checks. Every test injects the clock, the zone (read
from a test-local instance file), the store, the owner, the entrypoint and a
fake /proc, so nothing touches the operator's real state."""
from __future__ import annotations

import json
import os
import re
import shutil
import sys
import tempfile
import unittest
from datetime import datetime, timedelta, timezone
from pathlib import Path
from unittest import mock

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE))
sys.path.insert(0, str(HERE.parent / "settings"))

import enforce_belt_arming  # noqa: E402
import instance  # noqa: E402
import start_gate as sg  # noqa: E402

UTC = timezone.utc


def notification(entry_id: str) -> str:
    return ("<task-notification>\n<task-id>bx1</task-id>\n<tool-use-id>toolu_1</tool-use-id>\n"
            "<output-file>/tmp/x.output</output-file>\n<status>completed</status>\n"
            f"<summary>Background command \"start-gate fire {entry_id}\" completed (exit code 0)"
            "</summary>\n</task-notification>")


class StartGateCase(unittest.TestCase):
    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp(prefix="start-gate-test-"))
        self.store = self.tmp / "store"
        self.proc = self.tmp / "proc"
        self.proc.mkdir()
        (self.proc / "stat").write_text("cpu 1 2 3\nbtime 1000\n", encoding="utf-8")
        self.cwd = str(self.tmp / "work")
        self.other_cwd = str(self.tmp / "elsewhere")
        os.makedirs(self.cwd)
        os.makedirs(self.other_cwd)
        config = self.tmp / "config"
        (config / "harmonic-forge").mkdir(parents=True)
        (config / "harmonic-forge" / "instance.toml").write_text(
            'timezone = "America/Los_Angeles"\n', encoding="utf-8")
        with mock.patch.dict(os.environ, {"XDG_CONFIG_HOME": str(config)}):
            self.zone, defaulted = instance.timezone()
        self.assertFalse(defaulted)
        self.P = self.make_proc(100, 500)

    def tearDown(self):
        shutil.rmtree(self.tmp, ignore_errors=True)

    # -- helpers ----------------------------------------------------------
    def make_proc(self, pid: int, ticks: int, comm: str = "claude") -> tuple[int, float]:
        d = self.proc / str(pid)
        d.mkdir(exist_ok=True)
        (d / "comm").write_text(comm + "\n", encoding="utf-8")
        fields = ["S"] + ["0"] * 18 + [str(ticks)] + ["0"] * 5
        (d / "stat").write_text(f"{pid} ({comm}) " + " ".join(fields) + "\n", encoding="utf-8")
        return pid, enforce_belt_arming._process_start(str(self.proc), pid)

    def kill_proc(self, owner: tuple[int, float]) -> None:
        shutil.rmtree(self.proc / str(owner[0]))

    def at(self, y, mo, d, h, mi) -> datetime:
        return datetime(y, mo, d, h, mi, tzinfo=self.zone).astimezone(UTC)

    def evening(self, h, mi) -> datetime:
        return self.at(2026, 12, 12, h, mi)

    def prompt(self, text, now, owner=None, cwd=None, entrypoint=None, session="s1", zone="default"):
        payload = {"prompt": text, "session_id": session, "cwd": cwd or self.cwd}
        return sg.handle_prompt(payload, now=now, zone=self.zone if zone == "default" else zone,
                                store=self.store, owner=owner, entrypoint=entrypoint,
                                proc_root=str(self.proc))

    def session(self, source, now, owner=None, cwd=None, entrypoint=None):
        payload = {"source": source, "session_id": "s2", "cwd": cwd or self.cwd}
        return sg.handle_session(payload, now=now, store=self.store, owner=owner,
                                 entrypoint=entrypoint, proc_root=str(self.proc))

    def store_timed(self, text="at 9:01 pm, rebuild your queue", owner="P", now=None) -> str:
        out = self.prompt(text, now or self.evening(20, 0), owner=self.P if owner == "P" else owner)
        match = re.search(r"stored as ([0-9a-f]{8})", out["systemMessage"])
        self.assertIsNotNone(match, out)
        return match.group(1)

    def pending_ids(self) -> list[str]:
        d = self.store / "pending"
        return sorted(p.stem for p in d.glob("*.json")) if d.exists() else []

    @staticmethod
    def context(out) -> str:
        return (out or {}).get("hookSpecificOutput", {}).get("additionalContext", "")

    # -- AC tests ---------------------------------------------------------
    def test_timed_message_survives_clear_and_runs_at_its_time(self):
        text = "at 9:01 pm, rebuild your queue\nand run belt-and-suspenders"
        entry_id = self.store_timed(text)
        stored = json.loads((self.store / "pending" / f"{entry_id}.json").read_text(encoding="utf-8"))
        self.assertEqual(stored["text"], text)
        # The pre-clear waker fires after /clear: new session id, same owner process.
        out = self.prompt(notification(entry_id), self.evening(21, 2), owner=self.P, session="s-new")
        ctx = self.context(out)
        self.assertIn(f"Timed instruction {entry_id} is running from the store now. Say so in one line", ctx)
        self.assertTrue(ctx.endswith(text), ctx)
        self.assertEqual(self.pending_ids(), [])
        # A second fire delivers nothing.
        again = self.context(self.prompt(notification(entry_id), self.evening(21, 3), owner=self.P))
        self.assertNotIn("rebuild your queue", again)
        self.assertIn("already delivered", again)
        # SessionStart: `clear` emits nothing; `startup` with the owner gone re-arms only.
        second = self.store_timed("at 9:01 pm, second thing")
        self.assertIsNone(self.session("clear", self.evening(20, 30), owner=self.P))
        self.kill_proc(self.P)
        newer = self.make_proc(200, 900)
        ctx = self.context(self.session("startup", self.evening(20, 30), owner=newer))
        self.assertIn(f"start-gate fire {second}", ctx)
        self.assertNotIn("second thing", ctx)
        self.assertEqual(self.pending_ids(), [second])

    def test_session_started_after_the_time_runs_at_once(self):
        entry_id = self.store_timed()
        self.kill_proc(self.P)
        newer = self.make_proc(200, 900)
        ctx = self.context(self.session("startup", self.evening(21, 5), owner=newer))
        self.assertNotIn("rebuild your queue", ctx)
        self.assertEqual(self.pending_ids(), [entry_id])
        ctx = self.context(self.prompt("hi", self.evening(21, 5), owner=newer))
        self.assertIn(f"Timed instruction {entry_id} is running from the store now. Say so in one line", ctx)
        self.assertIn("at 9:01 pm, rebuild your queue", ctx)
        self.assertEqual(self.pending_ids(), [])

    def test_headless_session_delivers_nothing(self):
        entry_id = self.store_timed()
        self.kill_proc(self.P)
        for entrypoint in ("sdk-cli", "sdk-py"):
            self.assertIsNone(self.prompt("hi", self.evening(21, 5), entrypoint=entrypoint))
            self.assertIsNone(self.session("startup", self.evening(21, 5), entrypoint=entrypoint))
            self.assertIsNone(self.prompt("at 10:00 pm, other", self.evening(21, 5), entrypoint=entrypoint))
        self.assertEqual(self.pending_ids(), [entry_id])

    def test_other_live_owner_is_never_served(self):
        q = self.make_proc(300, 700)
        entry_id = self.store_timed(owner=q)
        self.assertIsNone(self.prompt("hi", self.evening(21, 5), owner=self.P))
        self.assertEqual(self.pending_ids(), [entry_id])
        # An entry stored with an unresolvable owner: the cwd fallback only.
        shutil.rmtree(self.store)
        orphan = self.store_timed(owner=None)
        self.assertIsNone(json.loads((self.store / "pending" / f"{orphan}.json")
                                     .read_text(encoding="utf-8"))["owner_pid"])
        self.assertIsNone(self.prompt("hi", self.evening(21, 5), owner=self.P, cwd=self.other_cwd))
        self.assertEqual(self.pending_ids(), [orphan])
        self.assertIn("rebuild your queue", self.context(self.prompt("hi", self.evening(21, 5), owner=self.P)))

    def test_reused_pid_is_treated_as_gone(self):
        q = self.make_proc(300, 700)
        entry_id = self.store_timed(owner=q)
        self.make_proc(300, 4000)  # the pid now belongs to a different claude process
        ctx = self.context(self.prompt("hi", self.evening(21, 5), owner=self.P))
        self.assertIn(f"Timed instruction {entry_id} is running", ctx)

    def test_early_fire_rearms_and_claims_nothing(self):
        entry_id = self.store_timed()
        ctx = self.context(self.prompt(notification(entry_id), self.evening(20, 30), owner=self.P))
        self.assertIn(f"description exactly `start-gate fire {entry_id}`", ctx)
        self.assertIn("sleep 1860;", ctx)
        self.assertIn("reply with nothing", ctx)
        self.assertNotIn("rebuild your queue", ctx)
        self.assertEqual(self.pending_ids(), [entry_id])

    def test_unparseable_time_is_held(self):
        for text, reading in (("25:61 rebuild", "none"), ("at 9.01pm rebuild", "9:01 pm")):
            out = self.prompt(text, self.evening(20, 0), owner=self.P)
            self.assertEqual(out["decision"], "block", text)
            self.assertIn(f"Reading I would use: {reading}.", out["reason"])
        out = self.prompt("at 9:01 pm, rebuild", self.evening(20, 0), owner=self.P, zone=None)
        self.assertEqual(out["decision"], "block")
        self.assertIn("none (zone unreadable)", out["reason"])
        self.assertEqual(self.pending_ids(), [])

    def test_untimed_stop_lands_at_once(self):
        entry_id = self.store_timed()
        for text in ("stop", "0.5 milestone: move F1869", "2.1.248 is out"):
            self.assertIsNone(self.prompt(text, self.evening(20, 10), owner=self.P), text)
        self.assertEqual(self.pending_ids(), [entry_id])

    def test_time_first_line_is_timed_whatever_else_it_says(self):
        entry_id = self.store_timed("9:01 pm stop everything")
        stored = json.loads((self.store / "pending" / f"{entry_id}.json").read_text(encoding="utf-8"))
        self.assertEqual(stored["text"], "9:01 pm stop everything")

    def test_never_volunteers_clock_readings(self):
        text = "at 9:01 pm, rebuild your queue"
        outs = []
        stored = self.prompt(text, self.evening(20, 0), owner=self.P)
        entry_id = re.search(r"stored as ([0-9a-f]{8})", stored["systemMessage"]).group(1)
        outs += [stored["systemMessage"], self.context(stored)]
        outs.append(self.context(self.prompt(notification(entry_id), self.evening(20, 30), owner=self.P)))
        self.kill_proc(self.P)
        newer = self.make_proc(200, 900)
        outs.append(self.context(self.session("startup", self.evening(20, 30), owner=newer)))
        delivered = self.context(self.prompt("hi", self.evening(21, 5), owner=newer))
        self.assertIn(text, delivered)
        outs.append(delivered.replace(text, ""))
        outs.append(self.context(self.prompt(notification(entry_id), self.evening(21, 6), owner=newer)))
        for message in outs:
            self.assertTrue(message)
            self.assertIsNone(re.search(r"\d{1,2}:\d{2}", message), message)
            self.assertIsNone(re.search(r"\b[ap]\.?m\b", message, re.I), message)

    def test_past_time_means_tomorrow(self):
        entry_id = self.store_timed("at 9:01 pm, x", now=self.evening(21, 30))
        start = datetime.fromisoformat(json.loads(
            (self.store / "pending" / f"{entry_id}.json").read_text(encoding="utf-8"))["start"])
        self.assertEqual(start, self.at(2026, 12, 13, 21, 1))
        # DST: the wall-clock date moves before localizing.
        start = sg.resolve((21, 1), self.at(2026, 3, 7, 22, 0), self.zone)
        self.assertEqual(start.isoformat(), "2026-03-08T21:01:00-07:00")
        self.assertEqual(start.astimezone(UTC), datetime(2026, 3, 9, 4, 1, tzinfo=UTC))
        # A spring-forward gap time is held.
        out = self.prompt("2:30 am rebuild", self.at(2026, 3, 7, 3, 0), owner=self.P)
        self.assertEqual(out["decision"], "block")

    # -- wiring -----------------------------------------------------------
    def test_main_never_writes_the_real_store_under_test(self):
        with mock.patch.object(sys, "stdin") as stdin, \
                mock.patch.object(sg, "handle_prompt") as handled:
            stdin.read.return_value = json.dumps({"hook_event_name": "UserPromptSubmit",
                                                  "prompt": "at 9:01 pm, x", "cwd": self.cwd})
            self.assertEqual(sg.main(), 0)
        handled.assert_not_called()

    def test_main_dispatches_by_event_name(self):
        payloads = ({"hook_event_name": "UserPromptSubmit", "prompt": "hi", "cwd": self.cwd},
                    {"hook_event_name": "SessionStart", "source": "startup", "cwd": self.cwd},
                    {"hook_event_name": "Stop"})
        with mock.patch.object(sg, "STORE", self.store), \
                mock.patch.dict(os.environ, {"CLAUDE_CODE_ENTRYPOINT": "cli"}), \
                mock.patch.object(sg, "handle_prompt", return_value=None) as prompt, \
                mock.patch.object(sg, "handle_session", return_value=None) as session:
            for payload in payloads:
                with mock.patch.object(sys, "stdin") as stdin:
                    stdin.read.return_value = json.dumps(payload)
                    self.assertEqual(sg.main(), 0)
        self.assertEqual(prompt.call_count, 1)
        self.assertEqual(session.call_count, 1)

    def test_grammar_boundaries(self):
        cases = {"9pm rebuild": "timed", "at 12:00 am, x": "timed", "21:01": "timed",
                 "13:00 pm x": "held", "at 9 . 01 x": "held", "9 apples": "untimed",
                 "10.5 pm x": "held", "F1835 at 9:01 pm": "untimed"}
        for line, kind in cases.items():
            self.assertEqual(sg.classify(line)[0], kind, line)
        self.assertEqual(sg.classify("at 12:00 am, x")[1], (0, 0))
        self.assertEqual(sg.classify("12pm x")[1], (12, 0))


if __name__ == "__main__":
    unittest.main()
