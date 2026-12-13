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
        for entrypoint in ("sdk-cli", "sdk-py"):
            self.assertIsNone(self.prompt("hi", self.evening(21, 5), entrypoint=entrypoint))
            self.assertIsNone(self.session("startup", self.evening(21, 5), entrypoint=entrypoint))
            self.assertIsNone(self.prompt("AT 10:00pm: other", self.evening(21, 5), entrypoint=entrypoint))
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
            self.assertIsNone(self.prompt(text, self.evening(20, 10), owner=self.P), text)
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
        with mock.patch.object(sys, "stdin") as stdin, \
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
        self.assertIsNone(self.prompt("hi", self.evening(20, 5), owner=self.P))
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
        cases = {"AT 25:61: x": "none", "AT 9.01pm: x": "none", "AT 9:01pm x": "none",
                 "AT 9:01 deploy": "none", "AT 9:5: x": "none", "AT 13pm: x": "none",
                 "AT 9pm:": "none"}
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
            prompt.assert_not_called()
            session.assert_not_called()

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
        self.assertEqual(sg.resolve((1, 45), pdt_130, self.zone).astimezone(UTC),
                         datetime(2026, 11, 1, 8, 45, tzinfo=UTC))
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
        self.assertIsNone(self.prompt("hi", self.evening(20, 5), owner=self.P))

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


if __name__ == "__main__":
    unittest.main()
