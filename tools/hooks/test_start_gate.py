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
import subprocess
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
        # Each is its own project root (start_gate.project_root), wherever the
        # temp directory lives.
        os.makedirs(os.path.join(self.cwd, ".git"))
        os.makedirs(os.path.join(self.other_cwd, ".git"))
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

    def store_timed(self, text="AT 9:01pm: rebuild your queue", owner="P", now=None) -> str:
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

    def assert_only_notes(self, out, msg=None) -> None:
        """Nothing but AC8 pending notes: not held, stored or delivered."""
        if out is None:
            return
        self.assertEqual(set(out), {"hookSpecificOutput"}, msg)
        for part in self.context(out).split("\n\n"):
            self.assertTrue(part.startswith("Pending timed instruction "), (msg, part))

    # -- AC tests ---------------------------------------------------------
    def test_timed_message_survives_clear_and_runs_at_its_time(self):
        text = "AT 9:01pm: rebuild your queue\nand run belt-and-suspenders"
        entry_id = self.store_timed(text)
        stored = json.loads((self.store / "pending" / f"{entry_id}.json").read_text(encoding="utf-8"))
        self.assertEqual(stored["text"], text)
        # The pre-clear waker fires after /clear: new session id, same owner process.
        out = self.prompt(notification(entry_id), self.evening(21, 2), owner=self.P, session="s-new")
        ctx = self.context(out)
        self.assertEqual(ctx, sg.delivery({"id": entry_id, "text": text}))
        self.assertNotIn("reply with nothing", ctx)
        self.assertEqual(self.pending_ids(), [])
        # A second fire delivers nothing.
        again = self.context(self.prompt(notification(entry_id), self.evening(21, 3), owner=self.P))
        self.assertNotIn("rebuild your queue", again)
        self.assertIn("already delivered", again)
        # SessionStart: `clear` and `startup` (owner gone) both re-arm only.
        second = self.store_timed("AT 9:01pm: second thing")
        ctx = self.context(self.session("clear", self.evening(20, 30), owner=self.P))
        self.assertIn(f"start-gate fire {second}", ctx)
        self.assertNotIn("second thing", ctx)
        self.kill_proc(self.P)
        newer = self.make_proc(200, 900)
        ctx = self.context(self.session("startup", self.evening(20, 30), owner=newer))
        self.assertIn(f"start-gate fire {second}", ctx)
        self.assertNotIn("second thing", ctx)
        self.assertEqual(self.pending_ids(), [second])

    def test_session_started_after_the_time_runs_at_once(self):
        """AC2 as reworded: a session started after the start time runs the
        entry at the session's first turn after the start time, and says so
        in one line. SessionStart alone starts no turn (ruled residual RR11);
        the name is kept because the handoff's kill checks bind it."""
        entry_id = self.store_timed()
        self.kill_proc(self.P)
        newer = self.make_proc(200, 900)
        ctx = self.context(self.session("startup", self.evening(21, 5), owner=newer))
        self.assertNotIn("rebuild your queue", ctx)
        self.assertEqual(self.pending_ids(), [entry_id])
        ctx = self.context(self.prompt("hi", self.evening(21, 5), owner=newer))
        self.assertIn(f"Timed instruction {entry_id} is running from the store now. Say so in one line", ctx)
        self.assertIn("AT 9:01pm: rebuild your queue", ctx)
        self.assertEqual(self.pending_ids(), [])

    def test_headless_session_delivers_nothing(self):
        entry_id = self.store_timed()
        self.kill_proc(self.P)
        for entrypoint in ("sdk-cli", "sdk-py", "remote", "unknown"):
            self.assertIsNone(self.prompt("hi", self.evening(21, 5), entrypoint=entrypoint))
            self.assertIsNone(self.session("startup", self.evening(21, 5), entrypoint=entrypoint))
            # Pass-2 survivor S3: an AT-shaped line is held, never run now.
            for text in ("AT 10:00pm: other", "at 10pm: other", f"AT cancel {entry_id}",
                         "AT 9:01: other"):
                out = self.prompt(text, self.evening(21, 5), entrypoint=entrypoint)
                self.assertEqual((out or {}).get("decision"), "block", (entrypoint, text))
                self.assertIn("not accepted in a non-interactive session", out["reason"])
        self.assertEqual(self.pending_ids(), [entry_id])
        self.assertEqual(sorted((self.store / "fired").glob("*.json")), [])
        self.assertFalse((self.store / "cancelled").exists())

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
        epoch = int(self.evening(21, 1).timestamp())
        self.assertIn(f"`n=$(( {epoch} - $(date +%s) ));", ctx)
        self.assertIn("reply with nothing", ctx)
        self.assertNotIn("rebuild your queue", ctx)
        self.assertEqual(self.pending_ids(), [entry_id])

    def test_unparseable_time_is_held(self):
        for text, reading in (("AT 25:61: rebuild", "none"), ("AT 9.01pm: rebuild", "none")):
            out = self.prompt(text, self.evening(20, 0), owner=self.P)
            self.assertEqual(out["decision"], "block", text)
            self.assertIn(f"Reading I would use: {reading}.", out["reason"])
        out = self.prompt("AT 9:01pm: rebuild", self.evening(20, 0), owner=self.P, zone=None)
        self.assertEqual(out["decision"], "block")
        self.assertIn("none (zone unreadable)", out["reason"])
        self.assertEqual(self.pending_ids(), [])

    def test_untimed_stop_lands_at_once(self):
        entry_id = self.store_timed()
        for text in ("stop", "0.5 milestone: move F1869", "2.1.248 is out"):
            self.assert_only_notes(self.prompt(text, self.evening(20, 10), owner=self.P), text)
        self.assertEqual(self.pending_ids(), [entry_id])

    def test_time_first_line_is_timed_whatever_else_it_says(self):
        entry_id = self.store_timed("AT 9:01pm: stop everything")
        stored = json.loads((self.store / "pending" / f"{entry_id}.json").read_text(encoding="utf-8"))
        self.assertEqual(stored["text"], "AT 9:01pm: stop everything")

    def test_never_volunteers_clock_readings(self):
        text = "AT 9:01pm: rebuild your queue"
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
        entry_id = self.store_timed("AT 9:01pm: x", now=self.evening(21, 30))
        start = datetime.fromisoformat(json.loads(
            (self.store / "pending" / f"{entry_id}.json").read_text(encoding="utf-8"))["start"])
        self.assertEqual(start, self.at(2026, 12, 13, 21, 1))
        # DST: the wall-clock date moves before localizing.
        start = sg.resolve((21, 1), self.at(2026, 3, 7, 22, 0), self.zone)
        self.assertEqual(start.isoformat(), "2026-03-08T21:01:00-07:00")
        self.assertEqual(start.astimezone(UTC), datetime(2026, 3, 9, 4, 1, tzinfo=UTC))
        # A spring-forward gap time is held.
        out = self.prompt("AT 2:30am: rebuild", self.at(2026, 3, 7, 3, 0), owner=self.P)
        self.assertEqual(out["decision"], "block")

    # -- wiring -----------------------------------------------------------
    def test_main_never_writes_the_real_store_under_test(self):
        # Pass-2 survivor S7: an interactive entrypoint is pinned, so only the
        # store guard can stop the call.
        with mock.patch.object(sys, "stdin") as stdin, \
                mock.patch.dict(os.environ, {"CLAUDE_CODE_ENTRYPOINT": "cli"}), \
                mock.patch.object(sg, "handle_prompt") as handled:
            stdin.read.return_value = json.dumps({"hook_event_name": "UserPromptSubmit",
                                                  "prompt": "AT 9:01pm: x", "cwd": self.cwd})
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

    # -- preclose pass-1 survivors (harmonic-forge#1835) ------------------
    def held_reading(self, text, now=None) -> str:
        out = self.prompt(text, now or self.evening(20, 0), owner=self.P)
        self.assertEqual((out or {}).get("decision"), "block", text)
        return re.search(r"Reading I would use: (.*?)\. Resend", out["reason"]).group(1)

    def test_store_write_failure_holds(self):
        # Survivor 1: the store path is a file, so the write fails; main holds.
        self.store.write_text("not a directory", encoding="utf-8")
        out = self.prompt("AT 9:01pm: merge F1835 and deploy", self.evening(20, 0), owner=self.P)
        self.assertEqual(out["decision"], "block")
        self.assertIn("9:01 pm (the store could not be written)", out["reason"])
        payload = {"hook_event_name": "UserPromptSubmit", "cwd": self.cwd,
                   "prompt": "AT 9:01pm: merge F1835 and deploy"}
        with mock.patch.object(sg, "STORE", self.store), \
                mock.patch.dict(os.environ, {"CLAUDE_CODE_ENTRYPOINT": "cli"}), \
                mock.patch.object(sg, "_zone", return_value=self.zone), \
                mock.patch.object(sg, "current_owner", return_value=None), \
                mock.patch.object(sys, "stdin") as stdin, \
                mock.patch("builtins.print") as printed:
            stdin.read.return_value = json.dumps(payload)
            self.assertEqual(sg.main(), 0)
        self.assertEqual(json.loads(printed.call_args.args[0])["decision"], "block")

    def test_naive_start_entry_is_unreadable_and_breaks_nothing(self):
        # Survivor 2: a start with no UTC offset is skipped, never compared.
        pending = self.store / "pending"
        pending.mkdir(parents=True)
        bad = pending / "deadbeef.json"
        bad.write_text(json.dumps({"id": "deadbeef", "text": "x", "start": "2026-01-01T00:00:00",
                                   "cwd": self.cwd, "owner_pid": None, "owner_start": None}),
                       encoding="utf-8")
        self.assertIsNone(sg._read_entry(bad))
        out = self.prompt("AT 9:01pm: merge F1835 and deploy", self.evening(20, 0), owner=self.P)
        self.assertIn("Do not act on any of it now", self.context(out))
        self.assert_only_notes(self.prompt("hi", self.evening(20, 5), owner=self.P))
        self.assertIsNone(self.session("startup", self.evening(21, 30), owner=self.P))
        self.assertTrue(bad.exists())

    def test_current_minute_is_due_now(self):
        # Survivor 3: "at 9:01 pm" sent at 21:01:20 runs now, not tomorrow.
        now = datetime(2026, 12, 12, 21, 1, 20, tzinfo=self.zone).astimezone(UTC)
        self.assertEqual(sg.resolve((21, 1), now, self.zone), self.at(2026, 12, 12, 21, 1))
        ctx = self.context(self.prompt("AT 9:01pm: rebuild your queue", now, owner=self.P))
        self.assertIn("names the current minute as its start, so it runs now", ctx)
        self.assertNotIn("Do not act", ctx)
        self.assertEqual(self.pending_ids(), [])
        # The minute before is past: tomorrow.
        self.assertEqual(sg.resolve((21, 0), now, self.zone), self.at(2026, 12, 13, 21, 0))

    def test_no_am_pm_with_hour_1_to_12_is_held(self):
        # Survivor 4: "AT 9:01" is ambiguous; 13-23 and 00 stay 24-hour.
        self.assertEqual(self.held_reading("AT 9:01: x", self.evening(20, 30)), "9:01 am")
        self.assertEqual(self.held_reading("AT 12:30: rebuild"), "12:30 pm")
        self.assertEqual(sg.classify("AT 00:30: rebuild")[:2], ("timed", (0, 30)))
        self.assertEqual(sg.classify("AT 13:00: rebuild")[:2], ("timed", (13, 0)))
        # The hold bound at hour 1 (pass-2 survivor 10).
        self.assertEqual(sg.classify("AT 1:30: rebuild")[:2], ("held", (1, 30)))
        self.assertEqual(sg.classify("AT 1:30am: rebuild")[:2], ("timed", (1, 30)))
        self.assertEqual(self.pending_ids(), [])

    def test_bare_hour_is_held(self):
        # Survivor 5: a bare hour with no minute and no am/pm, whatever the hour
        # (`AT 21: x` is held by this rule alone, not by the 1-12 rule).
        self.assertEqual(self.held_reading("AT 9: x"), "9:00 am")
        self.assertEqual(self.held_reading("AT 21: rebuild your queue"), "9:00 pm")
        self.assertEqual(self.held_reading("AT 0: rebuild"), "12:00 am")
        for text in ("9 amps is the breaker rating", "9 apples"):
            self.assertIsNone(self.prompt(text, self.evening(20, 0), owner=self.P), text)
        self.assertEqual(self.pending_ids(), [])

    # -- the `AT` keyword (design amendment, Q10/Q15) -----------------------
    def test_keyword_line_is_timed(self) -> None:
        cases = {"AT 9:01pm: x": (21, 1), "AT 21:01: x": (21, 1), "AT 9pm: x": (21, 0),
                 "AT 00:15: x": (0, 15), "\nAT 9pm: x": (21, 0), "AT 9:01PM: x": (21, 1),
                 "  \n\t\nAT 7am: x\nmore": (7, 0)}
        for text, hm in cases.items():
            self.assertEqual(sg.classify(text)[:2], ("timed", hm), repr(text))
            entry_id = self.store_timed(text)
            stored = json.loads((self.store / "pending" / f"{entry_id}.json")
                                .read_text(encoding="utf-8"))
            self.assertEqual(stored["text"], text)
        self.assertEqual(len(self.pending_ids()), len(cases))

    def test_near_miss_is_held_with_resend(self) -> None:
        for text in ("at 9:01pm: x", "At 9pm: deploy", " AT 9:01pm: x", "at 9:01 pm, deploy",
                     "\tAT 21:01: x", "\n  at 9 then deploy"):
            out = self.prompt(text, self.evening(20, 0), owner=self.P)
            self.assertEqual((out or {}).get("decision"), "block", repr(text))
            self.assertIn("Resend as `AT 9:01pm: …`", out["reason"], repr(text))
            self.assertEqual(sg.classify(text)[0], "held", repr(text))
        self.assertEqual(self.held_reading("at 9:01pm: x"), "9:01 pm")
        self.assertEqual(self.held_reading("at 9:01 pm, deploy"), "none")
        self.assertEqual(self.pending_ids(), [])

    def test_keyword_with_bad_time_is_held(self) -> None:
        # A readable time is named even when the line is otherwise wrong (S1).
        cases = {"AT 25:61: x": "none", "AT 9.01pm: x": "none", "AT 9:01pm x": "9:01 pm",
                 "AT 9:01 deploy": "9:01 am", "AT 9:5: x": "none", "AT 13pm: x": "none",
                 "AT 9pm:": "9:00 pm"}
        for text, reading in cases.items():
            self.assertEqual(self.held_reading(text), reading, text)
            self.assertEqual(sg.classify(text)[0], "held", text)
        # A spring-forward gap time is held with its reading.
        self.assertEqual(self.held_reading("AT 2:30am: rebuild", self.at(2026, 3, 7, 3, 0)),
                         "2:30 am")
        self.assertEqual(self.pending_ids(), [])

    def test_times_elsewhere_are_untimed(self) -> None:
        for text in ("n, at 9 then", "Deploy at 21:01Z", "the 3:00 cron failed",
                     "close F1835 at 9:01 pm", "9:01 pm, deploy", "21:01: deploy",
                     "9:01 pm, deploy\n" + notification("0badc0de")):
            self.assertEqual(sg.classify(text)[0], "untimed", repr(text))
            out = self.prompt(text, self.evening(20, 0), owner=self.P)
            self.assertNotEqual((out or {}).get("decision"), "block", repr(text))
        self.assertEqual(self.pending_ids(), [])

    def test_dedupe_ignores_another_live_owners_entry(self) -> None:
        first = self.store_timed()
        q = self.make_proc(300, 700)
        second = self.store_timed(owner=q)
        self.assertNotEqual(first, second)
        self.assertEqual(self.pending_ids(), sorted([first, second]))

    def test_dedupe_reuses_a_dead_owners_entry(self) -> None:
        first = self.store_timed()
        self.kill_proc(self.P)
        q = self.make_proc(300, 700)
        self.assertEqual(self.store_timed(owner=q), first)
        self.assertEqual(self.pending_ids(), [first])
        # An unresolvable owner reuses it too.
        self.assertEqual(self.store_timed(owner=None), first)
        self.assertEqual(self.pending_ids(), [first])

    def test_entries_are_keyed_on_the_project_root(self):
        # Survivor 7: a prompt from a subdirectory stores the project root.
        sub = os.path.join(self.cwd, "tools", "gh")
        os.makedirs(sub)
        self.assertEqual(sg.project_root(sub), os.path.realpath(self.cwd))
        out = self.prompt("AT 9:01pm: rebuild your queue", self.evening(20, 0), owner=self.P, cwd=sub)
        entry_id = re.search(r"stored as ([0-9a-f]{8})", out["systemMessage"]).group(1)
        stored = json.loads((self.store / "pending" / f"{entry_id}.json").read_text(encoding="utf-8"))
        self.assertEqual(stored["cwd"], os.path.realpath(self.cwd))
        self.kill_proc(self.P)
        newer = self.make_proc(200, 900)
        self.assertIn(f"start-gate fire {entry_id}",
                      self.context(self.session("startup", self.evening(20, 30), owner=newer)))
        other_sub = os.path.join(self.other_cwd, "tools")
        os.makedirs(other_sub)
        self.assertIsNone(self.prompt("hi", self.evening(21, 5), owner=newer, cwd=other_sub))
        self.assertIn(f"Timed instruction {entry_id}",
                      self.context(self.prompt("hi", self.evening(21, 5), owner=newer, cwd=sub)))

    def test_project_root_falls_back_to_cwd(self):
        plain = Path(tempfile.mkdtemp(prefix="start-gate-nogit-"))
        self.addCleanup(shutil.rmtree, plain, True)
        if any((p / ".git").exists() for p in (plain, *plain.parents)):
            self.skipTest("the temp directory sits inside a git checkout")
        self.assertEqual(sg.project_root(str(plain)), os.path.realpath(plain))

    def test_clear_rearms_a_waker_never_started(self):
        # Survivor 8: the storing turn ended before the sleep began, then /clear.
        entry_id = self.store_timed()
        ctx = self.context(self.session("clear", self.evening(20, 30), owner=self.P))
        self.assertIn(f"description exactly `start-gate fire {entry_id}`", ctx)
        self.assertEqual(self.pending_ids(), [entry_id])

    def test_waker_sleeps_to_the_absolute_start(self):
        # Survivor 10: the re-arm command does not depend on when it was issued.
        entry_id = self.store_timed()
        self.kill_proc(self.P)
        newer = self.make_proc(200, 900)
        early = self.context(self.session("startup", self.evening(20, 10), owner=newer))
        late = self.context(self.session("startup", self.evening(20, 50), owner=newer))
        self.assertEqual(early, late)
        command = re.search(r"command `([^`]+)`", early).group(1)
        self.assertIn(str(int(self.evening(21, 1).timestamp())), command)
        # Run with a start in the past: no sleep, and the fire line prints.
        past = sg.waker(entry_id, datetime.now(UTC) - timedelta(seconds=30))
        ran = subprocess.run(["bash", "-c", re.search(r"command `([^`]+)`", past).group(1)],
                             capture_output=True, text=True, timeout=10, check=False)
        self.assertEqual((ran.returncode, ran.stdout), (0, f"start-gate fire {entry_id}\n"), ran.stderr)

    def test_same_id_never_shares_or_replaces_an_entry(self):
        # Survivor 12: a concurrent writer that drew the same id published it
        # after any existence check (simulated: every exists() says no), and
        # another is mid-write under that id. Neither is replaced or consumed.
        pending = self.store / "pending"
        pending.mkdir(parents=True)
        (pending / "aaaaaaaa.json").write_text("first writer\n", encoding="utf-8")
        (pending / ".tmp-aaaaaaaa").write_text("writer in flight\n", encoding="utf-8")
        ids = iter(["aaaaaaaa", "bbbbbbbb"])
        with mock.patch.object(sg.secrets, "token_hex",
                               side_effect=lambda n: next(ids) if n == 4 else os.urandom(n).hex()), \
                mock.patch.object(sg.Path, "exists", return_value=False):
            entry_id = sg.store_entry(self.store, "x", self.evening(21, 1), self.cwd, None,
                                      self.evening(20, 0))
        self.assertEqual(entry_id, "bbbbbbbb")
        self.assertEqual((pending / "aaaaaaaa.json").read_text(encoding="utf-8"), "first writer\n")
        self.assertEqual((pending / ".tmp-aaaaaaaa").read_text(encoding="utf-8"), "writer in flight\n")
        self.assertEqual(sorted(p.name for p in pending.iterdir()),
                         [".tmp-aaaaaaaa", "aaaaaaaa.json", "bbbbbbbb.json"])

    def test_range_checks_hold(self):
        # Survivor 13: every out-of-range clause holds.
        for text in ("AT 9:75pm: x", "AT 24:00: x", "AT 0:30pm: x", "AT 13:00pm: x"):
            self.assertEqual(sg.classify(text)[:2], ("held", None), text)
        self.assertEqual(self.held_reading("AT 9.75pm: rebuild"), "none")
        self.assertEqual(self.pending_ids(), [])

    def test_headless_session_start_rearms_nothing(self):
        # Survivor 17: a not-yet-due entry, so the entrypoint guard is the only stop.
        self.store_timed()
        self.kill_proc(self.P)
        newer = self.make_proc(200, 900)
        self.assertIsNone(self.session("startup", self.evening(20, 30), owner=newer,
                                       entrypoint="sdk-cli"))
        self.assertTrue(self.context(self.session("startup", self.evening(20, 30), owner=newer)))
        for payload in ({"hook_event_name": "UserPromptSubmit", "prompt": "hi", "cwd": self.cwd},
                        {"hook_event_name": "SessionStart", "source": "startup", "cwd": self.cwd}):
            with mock.patch.object(sg, "STORE", self.store), \
                    mock.patch.dict(os.environ, {"CLAUDE_CODE_ENTRYPOINT": "sdk-py"}), \
                    mock.patch.object(sg, "handle_prompt") as prompt, \
                    mock.patch.object(sg, "handle_session") as session, \
                    mock.patch.object(sys, "stdin") as stdin:
                stdin.read.return_value = json.dumps(payload)
                self.assertEqual(sg.main(), 0)
            session.assert_not_called()
            # A prompt reaches handle_prompt with the entrypoint, so its AT
            # hold applies (pass-2 survivor S3); a SessionStart never does.
            if payload["hook_event_name"] == "UserPromptSubmit":
                self.assertEqual(prompt.call_args.kwargs["entrypoint"], "sdk-py")
            else:
                prompt.assert_not_called()

    def test_session_start_never_rearms_a_live_foreign_owner(self):
        # Survivor 18.
        q = self.make_proc(300, 700)
        self.store_timed(owner=q)
        self.assertIsNone(self.session("startup", self.evening(20, 30), owner=self.P))

    def test_claim_is_single_delivery(self):
        # Survivor 19.
        entry_id = self.store_timed()
        self.assertTrue(sg.claim(self.store, entry_id))
        self.assertFalse(sg.claim(self.store, entry_id))
        self.assertFalse(sg.claim(self.store, "0badc0de"))

    # -- preclose pass-2 survivors (harmonic-forge#1835 sticky-wicket PATCH) --
    def test_fall_back_night_resolves_in_utc(self):
        # Pass-2 survivor 5: 2026-11-01, 01:00-02:00 occurs twice in Los Angeles.
        pdt_130 = datetime(2026, 11, 1, 8, 30, tzinfo=UTC)
        pst_130 = datetime(2026, 11, 1, 9, 30, tzinfo=UTC)
        pst_150 = datetime(2026, 11, 1, 9, 50, tzinfo=UTC)
        # Both 1:45s still ahead: ambiguous, held (sticky-wicket S4 below).
        self.assertIsNone(sg.resolve((1, 45), pdt_130, self.zone))
        self.assertEqual(sg.resolve((1, 45), pst_130, self.zone).astimezone(UTC),
                         datetime(2026, 11, 1, 9, 45, tzinfo=UTC))
        self.assertEqual(sg.resolve((1, 45), pst_150, self.zone).astimezone(UTC),
                         datetime(2026, 11, 2, 9, 45, tzinfo=UTC))
        entry_id = self.store_timed("AT 1:45am: rebuild your queue", now=pst_130)
        start = datetime.fromisoformat(json.loads(
            (self.store / "pending" / f"{entry_id}.json").read_text(encoding="utf-8"))["start"])
        self.assertEqual(start, datetime(2026, 11, 1, 9, 45, tzinfo=UTC))

    def test_recursion_error_entry_is_unreadable_and_breaks_nothing(self):
        # Pass-2 survivor 7: a deeply nested pending file is skipped, not fatal.
        pending = self.store / "pending"
        pending.mkdir(parents=True)
        deep = pending / "deadbeef.json"
        deep.write_text('{"id": "deadbeef", "text": ' + "[" * 200000 + "]" * 200000 + "}",
                        encoding="utf-8")
        self.assertIsNone(sg._read_entry(deep))
        out = self.prompt("AT 9:01pm: rebuild your queue", self.evening(20, 0), owner=self.P)
        self.assertIn("Do not act on any of it now", self.context(out))
        self.assert_only_notes(self.prompt("hi", self.evening(20, 5), owner=self.P))

    def test_resend_of_a_stored_prompt_stores_nothing_new(self):
        # Pass-2 survivor 2: same text, start and project returns the pending id.
        first = self.store_timed()
        self.assertEqual(self.store_timed(), first)
        self.assertEqual(self.pending_ids(), [first])
        other = self.store_timed("AT 9:01pm: something else")
        self.assertNotEqual(other, first)
        self.assertEqual(self.pending_ids(), sorted([first, other]))

    def test_session_start_from_a_subdirectory_keys_on_the_project_root(self):
        # Pass-2 survivor 11: SessionStart maps its cwd to the project root too.
        entry_id = self.store_timed()
        self.kill_proc(self.P)
        newer = self.make_proc(200, 900)
        sub = os.path.join(self.cwd, "tools", "hooks")
        os.makedirs(sub)
        self.assertIn(f"start-gate fire {entry_id}",
                      self.context(self.session("startup", self.evening(20, 30), owner=newer, cwd=sub)))

    def test_symlinked_cwd_keys_on_the_real_path(self):
        # Pass-2 survivor 12: a symlink to the project keys on the real path.
        link = self.tmp / "link"
        link.symlink_to(self.cwd)
        self.assertEqual(sg.project_root(str(link)), os.path.realpath(self.cwd))
        out = self.prompt("AT 9:01pm: rebuild your queue", self.evening(20, 0), owner=None,
                          cwd=str(link))
        entry_id = re.search(r"stored as ([0-9a-f]{8})", out["systemMessage"]).group(1)
        self.assertIn(f"Timed instruction {entry_id}",
                      self.context(self.prompt("hi", self.evening(21, 5), owner=self.P)))


    # -- preclose reforge pass-1 survivors (harmonic-forge#1835) -------------
    def test_keyword_line_with_body_on_next_line_is_timed(self) -> None:
        # S1: the instruction may follow the keyword line.
        for text in ("AT 9:01pm:\nrebuild your queue and run belt-and-suspenders",
                     "AT 9:01pm:   \n\n  rebuild your queue"):
            self.assertEqual(sg.classify(text)[:2], ("timed", (21, 1)), repr(text))
            entry_id = self.store_timed(text)
            stored = json.loads((self.store / "pending" / f"{entry_id}.json")
                                .read_text(encoding="utf-8"))
            self.assertEqual(stored["text"], text)
        # No instruction anywhere: held, with the reading, never "none".
        for text in ("AT 9:01pm:", "AT 9:01pm:  \n \n\t", "\nAT 9pm:\n\u200b"):
            self.assertEqual(sg.classify(text)[0], "held", repr(text))
            self.assertNotEqual(self.held_reading(text), "none", repr(text))
        self.assertEqual(self.held_reading("AT 9:01pm: \n"), "9:01 pm")
        self.assertEqual(len(self.pending_ids()), 2)

    def test_no_space_near_miss_is_held(self) -> None:
        # S3: `at`/`AT` directly followed by a digit is a near-miss.
        for text in ("AT9:01pm: rebuild your queue", "at9pm, rebuild your queue", "At9: x",
                     "  aT9:01pm: x"):
            out = self.prompt(text, self.evening(20, 0), owner=self.P)
            self.assertEqual((out or {}).get("decision"), "block", repr(text))
            self.assertIn("Resend as `AT 9:01pm: …`", out["reason"], repr(text))
            self.assertEqual(sg.classify(text)[0], "held", repr(text))
        self.assertEqual(sg.classify("attention: deploy")[0], "untimed")
        self.assertEqual(self.pending_ids(), [])

    def test_zero_width_prefix_is_held(self) -> None:
        # S4: zero-width characters count as blank, and as a near-miss's indent.
        for zw in ("\u200b", "\u200c", "\u200d", "\u2060", "\ufeff"):
            for text in (zw + "AT 9:01pm: rebuild your queue", zw + "at9pm, deploy",
                         zw + zw + " at 9:01pm: x"):
                out = self.prompt(text, self.evening(20, 0), owner=self.P)
                self.assertEqual((out or {}).get("decision"), "block", repr(text))
                self.assertEqual(sg.classify(text)[0], "held", repr(text))
            # A zero-width-only first line is blank: the AT line below decides.
            text = zw + "\nAT 9:01pm: rebuild your queue"
            self.assertEqual(sg.first_nonblank_line(text), "AT 9:01pm: rebuild your queue")
            self.assertEqual(sg.classify(text)[:2], ("timed", (21, 1)), repr(text))
        self.assertEqual(self.pending_ids(), [])

    def run_main(self, prompt: str):
        """main() on one UserPromptSubmit; the printed JSON, or None."""
        payload = {"hook_event_name": "UserPromptSubmit", "cwd": self.cwd, "prompt": prompt}
        with mock.patch.object(sg, "STORE", self.store), \
                mock.patch.dict(os.environ, {"CLAUDE_CODE_ENTRYPOINT": "cli"}), \
                mock.patch.object(sg, "current_owner", return_value=self.P), \
                mock.patch.object(sys, "stdin") as stdin, \
                mock.patch("builtins.print") as printed:
            stdin.read.return_value = json.dumps(payload)
            self.assertEqual(sg.main(), 0)
        return json.loads(printed.call_args.args[0]) if printed.called else None

    def test_exception_on_at_prompt_holds(self) -> None:
        # S5/S6: any error on an AT or near-miss prompt holds it; an untimed
        # prompt still prints nothing.
        bad = UnicodeDecodeError("utf-8", b"\xff", 0, 1, "invalid start byte")
        # The backstop after the store (S6), and an error before classifying.
        for where, texts in (("_deliver_due", ("AT 11:59pm: run the belt",)),
                             ("project_root", ("AT 11:59pm: run the belt", "at 9:01pm: x",
                                               "AT9pm: x"))):
            with mock.patch.object(sg, "_zone", return_value=self.zone), \
                    mock.patch.object(sg, where, side_effect=bad):
                for text in texts:
                    out = self.run_main(text)
                    self.assertEqual((out or {}).get("decision"), "block", (where, text))
                    self.assertIn("could not process", out["reason"])
                for text in ("stop", "hi"):
                    self.assertIsNone(self.run_main(text), (where, text))

    def test_missing_tzdata_holds(self) -> None:
        # S5: no tz database raises ZoneInfoNotFoundError (a KeyError) for the
        # default zone; it is held as an unreadable zone.
        from zoneinfo import ZoneInfoNotFoundError  # noqa: PLC0415
        with mock.patch.object(instance, "timezone",
                               side_effect=ZoneInfoNotFoundError("No time zone found")):
            self.assertIsNone(sg._zone())
            out = self.run_main("AT 11:59pm: run the belt")
        self.assertEqual((out or {}).get("decision"), "block")
        self.assertIn("none (zone unreadable)", out["reason"])
        self.assertEqual(self.pending_ids(), [])

    def test_cleanup_failure_after_link_reports_stored(self) -> None:
        # S8 (post): a failed temp-file removal after the link is not a store failure.
        real_unlink = Path.unlink

        def unlink(path, *args, **kwargs):
            if path.name.startswith(".tmp-"):
                raise PermissionError(13, "Permission denied", str(path))
            return real_unlink(path, *args, **kwargs)

        with mock.patch.object(sg.Path, "unlink", unlink):
            out = self.prompt("AT 9:01pm: rebuild your queue", self.evening(20, 0), owner=self.P)
        self.assertNotEqual((out or {}).get("decision"), "block")
        entry_id = re.search(r"stored as ([0-9a-f]{8})", out["systemMessage"]).group(1)
        self.assertIn("Do not act on any of it now", self.context(out))
        self.assertEqual(self.pending_ids(), [entry_id])

    def test_dedupe_keeps_distinct_starts(self) -> None:
        # S7 (post): same text and project, different starts: two entries.
        text = "AT 9:01pm: rebuild your queue"
        first = sg.store_entry(self.store, text, self.at(2026, 12, 12, 21, 1), self.cwd,
                               self.P, self.evening(20, 0), str(self.proc))
        second = sg.store_entry(self.store, text, self.at(2026, 12, 13, 21, 1), self.cwd,
                                self.P, self.evening(21, 30), str(self.proc))
        self.assertNotEqual(first, second)
        self.assertEqual(self.pending_ids(), sorted([first, second]))

    # -- `AT cancel` (design amendment, operator decision 1 "a") --------------
    CLOCK = (r"\d{1,2}:\d{2}", r"\b[ap]\.?m\b")

    def cancel_reason(self, entry_id: str, now=None, owner="P", text=None) -> str:
        out = self.prompt(text or f"AT cancel {entry_id}", now or self.evening(20, 10),
                          owner=self.P if owner == "P" else owner)
        self.assertEqual((out or {}).get("decision"), "block", out)
        return out["reason"]

    def cancelled_ids(self) -> list[str]:
        d = self.store / "cancelled"
        return sorted(p.stem for p in d.glob("*.json")) if d.exists() else []

    def test_cancel_withdraws_pending_entry(self) -> None:
        entry_id = self.store_timed()
        self.assertIn(f"cancelled {entry_id}; it will not run", self.cancel_reason(entry_id))
        self.assertTrue((self.store / "cancelled" / f"{entry_id}.json").exists())
        self.assertFalse((self.store / "pending" / f"{entry_id}.json").exists())
        ctx = self.context(self.prompt("hi", self.evening(21, 5), owner=self.P))
        self.assertNotIn("rebuild your queue", ctx)
        self.assertNotIn(entry_id, ctx)

    def test_cancel_after_clear_same_owner(self) -> None:
        entry_id = self.store_timed()
        self.assertIn(f"start-gate fire {entry_id}",
                      self.context(self.session("clear", self.evening(20, 30), owner=self.P)))
        self.assertIn(f"cancelled {entry_id}; it will not run",
                      self.cancel_reason(entry_id, self.evening(20, 31)))
        self.assertEqual(self.cancelled_ids(), [entry_id])
        for source in ("clear", "startup", "resume"):
            self.assertNotIn(entry_id, self.context(
                self.session(source, self.evening(20, 40), owner=self.P)), source)

    def test_cancel_reports_each_state(self) -> None:
        ran = self.store_timed("AT 9:01pm: one")
        self.assertTrue(sg.claim(self.store, ran))
        self.assertIn(f"no pending entry {ran} for this session: already ran",
                      self.cancel_reason(ran))
        twice = self.store_timed("AT 9:01pm: two")
        self.cancel_reason(twice)
        self.assertIn(f"no pending entry {twice} for this session: already cancelled",
                      self.cancel_reason(twice))
        self.assertIn("no pending entry 0badc0de for this session: not found",
                      self.cancel_reason("0badc0de"))
        q = self.make_proc(300, 700)
        live = self.store_timed("AT 9:01pm: three", owner=q)
        self.assertIn(f"no pending entry {live} for this session: owned by another live session",
                      self.cancel_reason(live))
        r = self.make_proc(400, 800)
        out = self.prompt("AT 9:01pm: four", self.evening(20, 0), owner=r, cwd=self.other_cwd)
        elsewhere = re.search(r"stored as ([0-9a-f]{8})", out["systemMessage"]).group(1)
        self.kill_proc(r)
        self.assertIn(f"no pending entry {elsewhere} for this session: stored for another project",
                      self.cancel_reason(elsewhere))
        self.assertEqual(self.pending_ids(), sorted([live, elsewhere]))
        self.assertEqual(self.cancelled_ids(), [twice])

    def test_cancel_loses_race_to_delivery(self) -> None:
        entry_id = self.store_timed()
        real = sg.eligible

        def racing(entry, *args):
            # A delivery claims the entry between the cancel's read and its move.
            self.assertTrue(sg.claim(self.store, entry["id"]))
            return real(entry, *args)

        with mock.patch.object(sg, "eligible", racing):
            reason = self.cancel_reason(entry_id)
        self.assertIn(f"no pending entry {entry_id} for this session: already ran", reason)
        self.assertTrue((self.store / "fired" / f"{entry_id}.json").exists())
        self.assertFalse((self.store / "cancelled" / f"{entry_id}.json").exists())

    def test_cancel_near_miss_is_held_with_cancel_text(self) -> None:
        entry_id = self.store_timed()
        for text in (f"at cancel {entry_id}", f" AT cancel {entry_id}",
                     f"​AT cancel {entry_id}", f"ATcancel {entry_id}", "AT cancel",
                     "AT cancel xyz"):
            out = self.prompt(text, self.evening(20, 10), owner=self.P)
            self.assertEqual((out or {}).get("decision"), "block", repr(text))
            self.assertIn("AT cancel <8-hex id>", out["reason"], repr(text))
            self.assertEqual(sg.classify(text)[0], "cancel-held", repr(text))
        self.assertEqual(self.pending_ids(), [entry_id])
        self.assertEqual(self.cancelled_ids(), [])

    def test_cancel_uppercase_hex_id(self) -> None:
        with mock.patch.object(sg.secrets, "token_hex",
                               side_effect=lambda n: "1a2b3c4d" if n == 4 else os.urandom(n).hex()):
            self.assertEqual(self.store_timed(), "1a2b3c4d")
        self.assertIn("cancelled 1a2b3c4d; it will not run",
                      self.cancel_reason("1a2b3c4d", text="AT cancel 1A2B3C4D"))
        self.assertEqual(self.cancelled_ids(), ["1a2b3c4d"])
        self.assertEqual(self.pending_ids(), [])

    def test_cancel_with_trailing_text_says_rest_did_not_run(self) -> None:
        first = self.store_timed("AT 9:01pm: one")
        reason = self.cancel_reason(first, text=f"AT cancel {first}\n\nand then deploy F1835")
        self.assertIn(f"cancelled {first}; it will not run", reason)
        self.assertIn("the rest of this message did not run; resend it", reason.lower())
        second = self.store_timed("AT 9:01pm: two")
        self.assertNotIn("did not run", self.cancel_reason(second, text=f"AT cancel {second}\n  \n"))
        self.assertEqual(self.cancelled_ids(), sorted([first, second]))

    def test_pending_note_on_untimed_prompt(self) -> None:
        entry_id = self.store_timed()
        note = self.context(self.prompt("hi", self.evening(20, 10), owner=self.P))
        self.assertEqual(note, sg.pending_note({"id": entry_id,
                                                "text": "AT 9:01pm: rebuild your queue"}))
        self.assertIn(f"Pending timed instruction {entry_id}", note)
        self.assertIn('"rebuild your queue"', note)
        self.assertIn(f"AT cancel {entry_id}", note)
        for clock in self.CLOCK:
            self.assertIsNone(re.search(clock, note, re.I), note)

    def test_pending_note_omits_at_line(self) -> None:
        self.store_timed("AT 9:01pm: rebuild your queue")
        self.store_timed("AT 9:01pm:\n\n  run the belt\nand the queue")
        note = self.context(self.prompt("hi", self.evening(20, 10), owner=self.P))
        self.assertIn('"rebuild your queue"', note)
        self.assertIn('"run the belt and the queue"', note)
        self.assertNotIn("AT 9", note)
        self.assertNotIn("9:01", note)
        long = sg.instruction("AT 9pm: " + "x" * 100)
        self.assertEqual(len(long), 60)

    def test_no_note_on_injected_envelope(self) -> None:
        entry_id = self.store_timed()
        other = notification("0badc0de").replace("start-gate fire 0badc0de", "sleep 5")
        for text in (notification(entry_id), other):
            self.assertNotIn("Pending timed instruction", self.context(
                self.prompt(text, self.evening(20, 30), owner=self.P)), text)
        self.assertEqual(self.pending_ids(), [entry_id])

    def test_no_note_for_another_live_owners_entry(self) -> None:
        q = self.make_proc(300, 700)
        self.store_timed(owner=q)
        self.assertNotIn("Pending timed instruction",
                         self.context(self.prompt("hi", self.evening(20, 10), owner=self.P)))

    def test_waker_for_cancelled_id_says_cancelled(self) -> None:
        entry_id = self.store_timed()
        self.cancel_reason(entry_id)
        ctx = self.context(self.prompt(notification(entry_id), self.evening(21, 2), owner=self.P))
        self.assertIn(f"start-gate: {entry_id} was cancelled; reply with nothing.", ctx)
        self.assertNotIn("already delivered", ctx)

    def test_id_draw_skips_cancelled_ids(self) -> None:
        cancelled = self.store / "cancelled"
        cancelled.mkdir(parents=True)
        (cancelled / "aaaaaaaa.json").write_text("{}\n", encoding="utf-8")
        ids = iter(["aaaaaaaa", "bbbbbbbb"])
        with mock.patch.object(sg.secrets, "token_hex",
                               side_effect=lambda n: next(ids) if n == 4 else os.urandom(n).hex()):
            entry_id = sg.store_entry(self.store, "x", self.evening(21, 1), self.cwd, None,
                                      self.evening(20, 0))
        self.assertEqual(entry_id, "bbbbbbbb")
        self.assertEqual(self.pending_ids(), ["bbbbbbbb"])

    # -- preclose pass-2 survivors, reforge epoch (sticky-wicket PATCH) -------
    def test_pm_is_reported_as_pm_in_a_hold(self) -> None:
        # S1: a written am/pm is never dropped from the held reading.
        for text, reading in (("AT 9:01pm:5 things then rebuild", "9:01 pm"),
                              ("AT 9pm:2 tasks", "9:00 pm"), ("AT 9:01 pm:5 x", "9:01 pm"),
                              ("AT 9pm5: x", "9:00 pm"), ("AT 9:01am:5 x", "9:01 am")):
            self.assertEqual(sg.classify(text)[0], "held", text)
            self.assertEqual(self.held_reading(text), reading, text)
        self.assertEqual(self.pending_ids(), [])

    def test_non_interactive_main_holds_an_at_line(self) -> None:
        # S3: through main, an unconfirmed-interactive entrypoint holds an AT
        # line and passes an untimed one.
        for entrypoint in ("sdk-cli", "remote"):
            for text, held in (("AT 9:01pm: rebuild your queue", True), ("hi", False)):
                payload = {"hook_event_name": "UserPromptSubmit", "cwd": self.cwd, "prompt": text}
                with mock.patch.object(sg, "STORE", self.store), \
                        mock.patch.dict(os.environ, {"CLAUDE_CODE_ENTRYPOINT": entrypoint}), \
                        mock.patch.object(sg, "current_owner", return_value=self.P), \
                        mock.patch.object(sys, "stdin") as stdin, \
                        mock.patch("builtins.print") as printed:
                    stdin.read.return_value = json.dumps(payload)
                    self.assertEqual(sg.main(), 0)
                out = json.loads(printed.call_args.args[0]) if printed.called else None
                self.assertEqual((out or {}).get("decision") == "block", held, (entrypoint, text))
        self.assertEqual(self.pending_ids(), [])

    def test_fall_back_overlap_both_ahead_is_held(self) -> None:
        # S4: 2026-11-01 01:30 occurs twice in Los Angeles; sent at 00:30 PDT
        # (same date) or 22:00 PDT the evening before (next date), both are ahead.
        for now in (self.at(2026, 11, 1, 0, 30), self.at(2026, 10, 31, 22, 0)):
            self.assertIsNone(sg.resolve((1, 30), now, self.zone), now)
            self.assertEqual(self.held_reading("AT 1:30am: deploy", now), "1:30 am")
        # Once the first 1:30 is past, only the second is ahead: timed.
        after_first = datetime(2026, 11, 1, 8, 45, tzinfo=UTC)
        self.assertEqual(sg.resolve((1, 30), after_first, self.zone).astimezone(UTC),
                         datetime(2026, 11, 1, 9, 30, tzinfo=UTC))
        self.assertEqual(self.pending_ids(), [])

    def test_resend_of_a_due_entry_stores_nothing_new(self) -> None:
        # S5: the owner restarted before 9:01 pm; the operator resends the same
        # line at 9:10 pm. The due entry runs once now and nothing is stored
        # for tomorrow.
        text = "AT 9:01pm: rebuild your queue"
        entry_id = self.store_timed(text)
        self.kill_proc(self.P)
        newer = self.make_proc(200, 900)
        out = self.prompt(text, self.evening(21, 10), owner=newer)
        ctx = self.context(out)
        self.assertNotIn("systemMessage", out)
        self.assertIn(f"repeats timed instruction {entry_id}", ctx)
        self.assertIn(sg.delivery({"id": entry_id, "text": text}), ctx)
        self.assertNotIn("Do not act on any of it now", ctx)
        self.assertEqual(self.pending_ids(), [])

    def test_delivery_loses_to_cancel_reports_the_winner(self) -> None:
        # S8: the fire reads a due pending entry, then a cancel moves it before
        # the backstop's claim; the losing fire says where it went.
        entry_id = self.store_timed()
        real_claim = sg.claim

        def racing(store, claimed_id):
            self.assertIsNone(sg.cancel(store, claimed_id, self.P, os.path.realpath(self.cwd),
                                        str(self.proc)))
            return real_claim(store, claimed_id)

        with mock.patch.object(sg, "claim", racing):
            ctx = self.context(self.prompt(notification(entry_id), self.evening(21, 2),
                                           owner=self.P))
        self.assertEqual(ctx, f"start-gate: {entry_id} already cancelled; reply with nothing.")
        self.assertEqual(self.cancelled_ids(), [entry_id])

    # -- post-verdict survivors (harmonic-forge#838 check) --------------------
    def test_resend_with_a_lost_claim_promises_no_delivery(self) -> None:
        # PV2: a cancel moves the due entry before the backstop's claim on the
        # resend; nothing is delivered, so nothing promises a delivery.
        text = "AT 9:01pm: rebuild your queue"
        entry_id = self.store_timed(text)
        real_claim = sg.claim

        def racing(store, claimed_id):
            self.assertIsNone(sg.cancel(store, claimed_id, self.P, os.path.realpath(self.cwd),
                                        str(self.proc)))
            return real_claim(store, claimed_id)

        with mock.patch.object(sg, "claim", racing):
            out = self.prompt(text, self.evening(21, 10), owner=self.P)
        ctx = self.context(out)
        self.assertNotIn("systemMessage", out)
        self.assertIn(f"repeats timed instruction {entry_id}", ctx)
        self.assertNotIn("delivered below", ctx)
        self.assertNotIn("running from the store", ctx)
        self.assertIn(f"start-gate: {entry_id} already cancelled", ctx)
        self.assertEqual(self.pending_ids(), [])

    def test_settled_lines_beside_a_delivery_never_say_reply_with_nothing(self) -> None:
        # PV3: one notification fires a due entry and two cancelled ones.
        live = self.store_timed("AT 9:01pm: rebuild your queue")
        gone = [self.store_timed(f"AT 9:01pm: task {n}") for n in (1, 2)]
        for entry_id in gone:
            self.cancel_reason(entry_id)
        later = self.store_timed("AT 9:30pm: later task")
        prompt = "\n".join([notification(live)] + [notification(i) for i in gone + [later]])
        ctx = self.context(self.prompt(prompt, self.evening(21, 2), owner=self.P))
        self.assertIn(f"Timed instruction {live} is running from the store now", ctx)
        for entry_id in gone:
            self.assertIn(f"start-gate: {entry_id} was cancelled.", ctx)
        self.assertIn(f"start-gate fire {later}", ctx)
        self.assertNotIn("reply with nothing", ctx)

    def test_pending_note_redacts_clock_tokens(self) -> None:
        # S9 (operator Q3): the note carries no clock reading, even from the body.
        entry_id = self.store_timed("AT 9:01pm: rebuild the queue, then at 10:30pm run the belt")
        self.store_timed("AT 9:01pm: at 7 a.m. and 21:45 and 6pm, ping")
        note = self.context(self.prompt("hi", self.evening(20, 10), owner=self.P))
        self.assertIn(f'{entry_id}: "rebuild the queue, then at <time> run the belt"', note)
        self.assertIn('"at <time> and <time> and <time>, ping"', note)
        for clock in self.CLOCK:
            self.assertIsNone(re.search(clock, note, re.I), note)


if __name__ == "__main__":
    unittest.main()
