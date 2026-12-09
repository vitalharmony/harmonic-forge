"""harmonic-forge#1338: the `/afk` toggle (UserPromptSubmit) against a temporary HOME."""
import json
import os
import re
import tempfile
import threading
import time
import unittest
from pathlib import Path
from unittest import mock

import afk_toggle


class ToggleCase(unittest.TestCase):
    def setUp(self) -> None:
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.home = Path(tmp.name)
        patcher = mock.patch.dict(os.environ, {"HOME": str(self.home)})
        patcher.start()
        self.addCleanup(patcher.stop)
        self.ws_a = self.home / "ws-a"
        self.ws_b = self.home / "ws-b"
        self.ws_a.mkdir()
        self.ws_b.mkdir()

    def typed(self, prompt, cwd=None, entrypoint="cli"):
        return afk_toggle.toggle({"prompt": prompt, "session_id": "s", "cwd": str(cwd or self.ws_a)},
                                 entrypoint)

    def queue(self, cwd, command):
        afk_toggle.append_queue({"cwd": str(cwd), "workspace": afk_toggle.workspace_of(str(cwd)),
                                 "command": command, "ts": "2026-11-12T00:00:00Z"})

    def test_on_status_off(self):
        self.assertIn("ON", self.typed("/afk on"))
        self.assertTrue(afk_toggle.state_path().exists())
        self.assertIn("ON since", self.typed("  /afk status "))
        self.assertIn("ON since", self.typed("/afk"))
        self.assertIn("OFF", self.typed("/afk off"))
        self.assertFalse(afk_toggle.state_path().exists())

    def test_prose_around_the_command_changes_nothing(self):
        for prompt in ("please /afk on now", "/afk on please", "I typed /afk on", "/afk onn"):
            self.typed(prompt)
            self.assertFalse(afk_toggle.state_path().exists(), prompt)
        self.typed("/afk on")
        for prompt in ("then /afk off", "/afk off later"):
            self.typed(prompt)
            self.assertTrue(afk_toggle.state_path().exists(), prompt)

    def test_non_interactive_entrypoint_cannot_turn_on(self):
        self.assertIn("nothing changed", self.typed("/afk on", entrypoint="sdk-py"))
        self.assertFalse(afk_toggle.state_path().exists())

    def test_off_honored_from_non_interactive(self):
        self.typed("/afk on")
        self.typed("/afk off", entrypoint=None)
        self.assertFalse(afk_toggle.state_path().exists())

    def test_headless_off_leaves_queue_for_interactive_off(self):
        self.typed("/afk on")
        self.queue(self.ws_a, "gh issue close 7")
        message = self.typed("/afk off", entrypoint="sdk-py")
        self.assertIn("OFF", message)
        self.assertIn("interactive `/afk off`", message)
        self.assertNotIn("gh issue close 7", message)
        self.assertFalse(afk_toggle.state_path().exists())
        self.assertTrue(afk_toggle.queue_path().exists())
        self.assertEqual(self.archives(), [])
        later = self.typed("/afk off")
        self.assertIn(f"1. time: 2026-11-12T00:00:00Z; cwd: {json.dumps(str(self.ws_a))}; "
                      f"command: {json.dumps('gh issue close 7')}", later)
        self.assertFalse(afk_toggle.queue_path().exists())

    def archives(self):
        return sorted(afk_toggle.state_dir().glob("drained-*.jsonl"))

    def test_off_drains_every_workspace(self):
        self.typed("/afk on")
        self.queue(self.ws_a, "gh issue close 1")
        self.queue(self.ws_b, "gh issue close 2")
        self.queue(self.ws_a, "gh issue close 3")
        message = self.typed("/afk off", cwd=self.ws_a)
        for i, (cwd, n) in enumerate(((self.ws_a, 1), (self.ws_b, 2), (self.ws_a, 3)), 1):
            self.assertIn(f"{i}. time: 2026-11-12T00:00:00Z; cwd: {json.dumps(str(cwd))}; "
                          f"command: {json.dumps(f'gh issue close {n}')}", message)
        self.assertNotIn("```", message)
        self.assertNotIn("cd ", message)
        self.assertIn(str(self.archives()[0]), message)
        self.assertTrue(message.endswith(afk_toggle.RERUN_SENTENCE))
        self.assertIn("Ask the session to re-run any of these; do not paste them into a "
                      "terminal (hooks would not run).", message)
        self.assertFalse(afk_toggle.queue_path().exists())

    def test_hostile_command_listed_intact_as_json(self):
        self.typed("/afk on")
        command = 'gh issue close 7 --comment "done `rm -rf ~`"\necho \'x\''
        self.queue(self.ws_a, command)
        message = self.typed("/afk off")
        self.assertIn(f"command: {json.dumps(command)}", message)
        self.assertNotIn(command, message)
        self.assertNotIn("cd ", message)
        self.assertNotIn("```", message)
        self.assertTrue(message.endswith(afk_toggle.RERUN_SENTENCE))

    def test_append_blocked_on_off_lock_writes_nothing(self):
        """The append passed its outer is_on() check, then blocks on the lock
        `_off` holds; it must see afk off, write nothing, and so the caller
        never denies: the command is never lost."""
        self.typed("/afk on")
        self.queue(self.ws_a, "gh issue close 1")
        self.assertTrue(afk_toggle.is_on())  # the outer check the append passed
        real_unlink = Path.unlink
        worker, results = [], []

        def racing_unlink(path, *a, **kw):
            if path == afk_toggle.state_path() and not worker:
                t = threading.Thread(target=lambda: results.append(afk_toggle.append_queue(
                    {"cwd": str(self.ws_b), "command": "gh issue close 9"})))
                t.start()
                worker.append(t)
                time.sleep(0.3)
            return real_unlink(path, *a, **kw)

        with mock.patch.object(Path, "unlink", racing_unlink):
            message = self.typed("/afk off")
        worker[0].join(5)
        self.assertEqual(results, [False])  # wrote nothing
        self.assertNotIn("gh issue close 9", message)
        self.assertFalse(afk_toggle.queue_path().exists())
        archived = "".join(a.read_text() for a in self.archives())
        self.assertNotIn("gh issue close 9", archived)
        # Never lost: False means afk_defer returns no deny, so batch_auth asks.

    def test_second_off_prints_nothing(self):
        self.typed("/afk on")
        self.queue(self.ws_a, "gh issue close 1")
        self.typed("/afk off")
        again = self.typed("/afk off", cwd=self.ws_b)
        self.assertNotIn("gh issue close", again)
        self.assertNotIn("```", again)
        self.assertIn("OFF", again)

    def test_unreadable_archive_keeps_file_and_reports_path(self):
        self.typed("/afk on")
        self.queue(self.ws_a, "gh issue close 1")
        with mock.patch.object(Path, "read_text", side_effect=OSError("boom")):
            message = self.typed("/afk off")
        archives = self.archives()
        self.assertEqual(len(archives), 1)
        self.assertIn(str(archives[0]), message)
        self.assertIn("afk is OFF", message)
        self.assertNotIn("nothing changed", message)
        self.assertFalse(afk_toggle.state_path().exists())
        self.assertIn("gh issue close 1", archives[0].read_text())

    def test_append_during_drain_is_kept(self):
        self.typed("/afk on")
        self.queue(self.ws_a, "gh issue close 1")
        real_replace = os.replace
        worker, results = [], []

        def racing_replace(src, dst):
            t = threading.Thread(target=lambda: results.append(afk_toggle.append_queue(
                {"cwd": str(self.ws_b), "command": "gh issue close 9"})))
            t.start()
            worker.append(t)
            time.sleep(0.3)
            return real_replace(src, dst)

        with mock.patch.object(afk_toggle.os, "replace", racing_replace):
            message = self.typed("/afk off")
        worker[0].join(5)
        self.assertIn("gh issue close 1", message)
        # The racing append waited on the lock, saw afk off, and wrote nothing:
        # no line is lost silently, none is printed twice.
        self.assertEqual(results, [False])
        self.assertFalse(afk_toggle.queue_path().exists())

    def test_append_writes_nothing_once_off(self):
        self.assertFalse(afk_toggle.append_queue({"command": "gh issue close 1"}))
        self.assertFalse(afk_toggle.queue_path().exists())

    def test_drained_lines_are_kept_in_archive(self):
        self.typed("/afk on")
        self.queue(self.ws_a, "gh issue close 1")
        self.queue(self.ws_b, "gh issue close 2")
        self.typed("/afk off", cwd=self.ws_a)
        kept = [json.loads(l)["command"] for l in self.archives()[0].read_text().splitlines()]
        self.assertEqual(kept, ["gh issue close 1", "gh issue close 2"])


class LastActionCase(unittest.TestCase):
    """harmonic-forge#1398: one record per lane, written only by a posting tool."""

    def setUp(self) -> None:
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        patcher = mock.patch.dict(os.environ, {"HOME": tmp.name})
        patcher.start()
        self.addCleanup(patcher.stop)

    def test_a_record_reads_back_as_its_age(self):
        self.assertTrue(afk_toggle.record_lane_action("1", now=1000.0))
        self.assertEqual(afk_toggle.last_action_age("1", now=1090.0), 90.0)

    def test_lane_spellings_agree(self):
        for spelling in ("1", "l1", "L1"):
            afk_toggle.record_lane_action(spelling, now=2000.0)
            self.assertEqual(afk_toggle.last_action_age("l1", now=2001.0), 1.0)

    def test_a_lane_2_post_never_resets_lane_1(self):
        afk_toggle.record_lane_action("1", now=1000.0)
        afk_toggle.record_lane_action("2", now=5000.0)
        self.assertEqual(afk_toggle.last_action_age("1", now=5000.0), 4000.0)
        self.assertEqual(afk_toggle.last_action_age("2", now=5000.0), 0.0)

    def test_an_explicit_lane_does_not_depend_on_the_environment(self):
        env = {k: v for k, v in os.environ.items() if k != "LANE"}
        with mock.patch.dict(os.environ, env, clear=True):
            self.assertTrue(afk_toggle.record_lane_action("2", now=10.0))
        with mock.patch.dict(os.environ, {"LANE": "1"}):
            afk_toggle.record_lane_action("2", now=20.0)
        self.assertEqual(afk_toggle.last_action_age("2", now=21.0), 1.0)
        self.assertIsNone(afk_toggle.last_action_age("1", now=21.0))

    def test_the_lane_comes_from_the_environment_by_default(self):
        with mock.patch.dict(os.environ, {"LANE": "1"}):
            self.assertTrue(afk_toggle.record_lane_action(now=10.0))
        self.assertIsNotNone(afk_toggle.last_action_age("1", now=11.0))

    def test_a_session_with_no_lane_records_nothing(self):
        env = {k: v for k, v in os.environ.items() if k != "LANE"}
        with mock.patch.dict(os.environ, env, clear=True):
            self.assertFalse(afk_toggle.record_lane_action())
        self.assertFalse(list(afk_toggle.state_dir().glob("last_action-*")) if afk_toggle.state_dir().exists() else [])

    def test_an_unknown_lane_records_nothing(self):
        self.assertFalse(afk_toggle.record_lane_action("4"))
        self.assertFalse(afk_toggle.record_lane_action("x"))

    def test_no_record_future_or_garbled_reads_as_none(self):
        self.assertIsNone(afk_toggle.last_action_age("1"))
        afk_toggle.record_lane_action("1", now=9000.0)
        self.assertIsNone(afk_toggle.last_action_age("1", now=100.0))
        afk_toggle.last_action_path("1").write_text("garbled")
        self.assertIsNone(afk_toggle.last_action_age("1", now=9500.0))

    def test_a_failed_write_never_raises(self):
        with mock.patch.object(afk_toggle, "_atomic_write", side_effect=OSError("disk full")):
            self.assertFalse(afk_toggle.record_lane_action("1"))

    def test_the_belt_heartbeat_never_writes_a_lane_action(self):
        import sys  # noqa: PLC0415
        sys.path.insert(0, str(Path(__file__).resolve().parent.parent / "lane"))
        import belt_heartbeat  # noqa: PLC0415
        belt_heartbeat.write("l1", "vh")
        self.assertIsNone(afk_toggle.last_action_age("1"))

    def test_a_closed_stderr_never_makes_the_record_raise(self):
        with mock.patch.object(afk_toggle, "_atomic_write", side_effect=OSError("disk full")), \
                mock.patch("builtins.print", side_effect=ValueError("I/O operation on closed file")):
            self.assertFalse(afk_toggle.record_lane_action("1"))


class OwedCase(unittest.TestCase):
    """harmonic-forge#1794: `/afk off` lists the open task-list entries waiting
    on the operator, read from task stores under the patched HOME only."""

    NOW = 2_000_000_000.0

    def setUp(self) -> None:
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.home = Path(tmp.name)
        patcher = mock.patch.dict(os.environ, {"HOME": str(self.home)})
        patcher.start()
        self.addCleanup(patcher.stop)
        self.tasks = self.home / ".claude" / "tasks"
        self.tasks.mkdir(parents=True)
        clock = mock.patch.object(afk_toggle.time, "time", return_value=self.NOW)
        clock.start()
        self.addCleanup(clock.stop)

    def entry(self, session, task_id, subject, owner="operator", status="pending",
              age=60.0, store=None, **metadata):
        base = (store or self.tasks) / session
        base.mkdir(parents=True, exist_ok=True)
        path = base / f"{task_id}.json"
        path.write_text(json.dumps({"id": str(task_id), "subject": subject, "status": status,
                                    "metadata": {"owner": owner, **metadata}}))
        os.utime(path, (self.NOW - age, self.NOW - age))
        return path

    def off(self):
        afk_toggle.toggle({"prompt": "/afk on", "session_id": "s", "cwd": str(self.home)}, "cli")
        return afk_toggle.toggle({"prompt": "/afk off", "session_id": "s", "cwd": str(self.home)},
                                 "cli")

    def test_operator_entries_are_listed_when_nothing_was_queued(self):
        self.entry("sess-aaaa1111", 1, "F1767 — pushed · waiting on YOU: FORCE F1767")
        self.entry("sess-aaaa1111", 2, "F1769 — PR open · waiting on YOU: BATCH F1769")
        message = self.off()
        self.assertNotEqual(message, "afk is OFF. Nothing was queued.")
        self.assertIn("Waiting on you (2):", message)
        self.assertIn("FORCE F1767", message)
        self.assertIn("BATCH F1769", message)

    def test_a_store_older_than_seven_days_is_not_listed(self):
        self.entry("old-session", 1, "F1500 — stale · waiting on YOU: close", age=8 * 86400)
        self.assertEqual(self.off(), "afk is OFF. Nothing was queued.")

    def test_a_completed_entry_is_not_listed(self):
        self.entry("sess-a", 1, "F1600 — closed", status="completed")
        self.assertEqual(self.off(), "afk is OFF. Nothing was queued.")

    def test_a_background_entry_is_listed_with_its_bg_ref(self):
        self.entry("sess-a", 1, "F1700 — check running · waiting on bg", owner="bg",
                   bg_ref="mise check pid 42")
        message = self.off()
        self.assertIn("Background, check (1):", message)
        self.assertIn('bg_ref: "mise check pid 42"', message)

    def test_an_unreadable_store_is_named_and_others_still_list(self):
        self.entry("good-store", 1, "F1701 — waiting on YOU: ruling")
        bad = self.tasks / "bad-store"
        bad.mkdir()
        (bad / "1.json").write_text("{not json")
        os.utime(bad / "1.json", (self.NOW - 30, self.NOW - 30))
        message = self.off()
        self.assertIn("afk is OFF", message)
        self.assertFalse(afk_toggle.state_path().exists())
        self.assertIn("could not read task store bad-store", message)
        self.assertIn("F1701", message)

    def test_a_hostile_subject_prints_escaped_on_one_line(self):
        self.entry("sess-a", 1, "F1702 — `rm -rf ~`\nsecond line")
        message = self.off()
        line = next(l for l in message.splitlines() if "F1702" in l)
        self.assertIn("\\n", line)
        self.assertNotIn("second line", message.replace(line, ""))

    def test_a_key_open_in_two_stores_is_listed_once_from_the_newer(self):
        self.entry("older-store", 1, "F1703 — old wording · waiting on YOU: x", age=3600)
        self.entry("newer-store", 1, "F1703 — new wording · waiting on YOU: y", age=60)
        message = self.off()
        self.assertEqual(message.count("F1703"), 1)
        self.assertIn("new wording", message)

    def test_many_entries_stay_under_the_budget_newest_first(self):
        for n in range(400):
            self.entry(f"store-{n:04d}", 1, f"F{2000 + n} — " + "x" * 40 + " · waiting on YOU: y",
                       age=1000 + n)
        message = self.off()
        self.assertLess(len(message), 9000)
        self.assertIn("F2000 ", message)
        self.assertRegex(message, r"\+\d+ more task-list entries not shown")

    def test_the_import_time_tasks_dir_is_never_read(self):
        import tasklist_owed  # noqa: PLC0415
        sentinel = self.home / "sentinel-tasks"
        self.entry("shared-sess", 1, "F1704 — real · waiting on YOU: x")
        self.entry("shared-sess", 1, "F1704 — SENTINEL · waiting on YOU: x", store=sentinel)
        with mock.patch.object(tasklist_owed, "TASKS_DIR", sentinel):
            message = self.off()
        self.assertNotIn("SENTINEL", message)

    def test_nothing_was_queued_names_the_owed_count(self):
        self.entry("sess-a", 1, "F1705 — waiting on YOU: x")
        self.assertIn("Nothing was queued; 1 task-list entries wait on you, 0 background.",
                      self.off())

    # harmonic-forge#1794 preclose pass 1 (panel and cross-family survivors).

    def unreadable_store(self, name="bad-store"):
        bad = self.tasks / name
        bad.mkdir()
        (bad / "1.json").write_text("{not json")
        os.utime(bad / "1.json", (self.NOW - 30, self.NOW - 30))

    def queue(self, commands):
        afk_toggle.toggle({"prompt": "/afk on", "session_id": "s", "cwd": str(self.home)}, "cli")
        for command in commands:
            afk_toggle.append_queue({"ts": "t", "cwd": "/w", "command": command})
        return afk_toggle.toggle({"prompt": "/afk off", "session_id": "s", "cwd": str(self.home)},
                                 "cli")

    def test_p1_a_failure_line_survives_the_budget_and_is_not_counted(self):
        for n in range(150):
            self.entry(f"store-{n:04d}", 1, f"F{3000 + n} — " + "x" * 60 + " · waiting on YOU",
                       age=1000 + n)
        self.unreadable_store()
        message = self.off()
        self.assertIn("could not read task store bad-store", message)
        shown = sum(1 for line in message.splitlines() if line.startswith("session "))
        hidden = int(re.search(r"\+(\d+) more task-list entries", message).group(1))
        self.assertEqual(shown + hidden, 150)

    def test_p1_a_failure_line_survives_a_queue_that_fills_the_budget(self):
        self.entry("sess-a", 1, "F3200 — waiting on YOU: x")
        self.unreadable_store()
        message = self.queue(["echo " + "q" * 200 for _ in range(60)])
        self.assertIn("could not read task store bad-store", message)
        self.assertIn("1 task-list entries wait on you, 0 background; not shown (message budget).",
                      message)

    def test_p1_the_newest_entry_decides_a_key_whatever_its_status(self):
        self.entry("older-store", 1, "F3201 — waiting on YOU: x", age=3600)
        self.entry("newer-store", 1, "F3201 — done", status="completed", age=60)
        self.entry("older-store", 2, "F3202 — waiting on YOU: y", age=3600)
        self.entry("newer-store", 2, "F3202 — mine now", owner="lane1", age=60)
        message = self.off()
        self.assertNotIn("F3201", message)
        self.assertNotIn("F3202", message)

    @unittest.skipIf(os.geteuid() == 0, "root lists any directory")
    def test_p1_an_unlistable_store_is_named(self):
        self.entry("locked-store", 1, "F3203 — waiting on YOU: x")
        locked = self.tasks / "locked-store"
        locked.chmod(0)
        self.addCleanup(locked.chmod, 0o700)
        message = self.off()
        self.assertIn("could not read task store locked-store", message)
        self.assertIn("afk is OFF", message)

    def test_p1_queued_text_is_never_rewritten(self):
        self.entry("sess-a", 1, "F3204 — waiting on YOU: x")
        command = 'gh issue comment 1 --body "afk is OFF. Nothing was queued"'
        message = self.queue([command])
        self.assertIn(json.dumps(command), message)
        self.assertNotIn("wait on you, 0 background", message.split("\n", 1)[1].split("Waiting")[0])

    def test_p1_within_one_store_the_newest_entry_is_listed(self):
        self.entry("one-store", 1, "F3205 — stale wording · waiting on YOU", age=3600)
        self.entry("one-store", 2, "F3205 — fresh wording · waiting on YOU", age=60)
        message = self.off()
        self.assertIn("fresh wording", message)
        self.assertNotIn("stale wording", message)

    def test_p1_still_on_never_lists_owed_entries(self):
        self.entry("sess-a", 1, "F3206 — waiting on YOU: x")
        with mock.patch.object(afk_toggle, "_drain",
                               return_value="afk is STILL ON: the state file could not be removed."):
            message = afk_toggle._off({"prompt": "/afk off"})
        self.assertNotIn("Waiting on you", message)
        self.assertNotIn("F3206", message)

    def test_xf_a_long_subject_is_clipped_and_later_entries_still_show(self):
        self.entry("sess-a", 1, "F3207 — " + "z" * 20000, age=60)
        self.entry("sess-a", 2, "F3208 — short · waiting on YOU", age=120)
        message = self.off()
        self.assertIn("F3208", message)
        clipped = next(line for line in message.splitlines() if "F3207" in line)
        self.assertEqual(len(clipped), afk_toggle.LINE_LIMIT)
        self.assertLess(len(message), afk_toggle.MESSAGE_BUDGET)

    def test_xf_an_unfitting_line_is_skipped_not_a_stop(self):
        with mock.patch.object(afk_toggle, "LINE_LIMIT", 100_000):
            self.entry("sess-a", 1, "F3214 — " + "z" * 20000, age=60)
            self.entry("sess-a", 2, "F3215 — short · waiting on YOU", age=120)
            message = self.off()
        self.assertIn("F3215", message)
        self.assertIn("+1 more task-list entries not shown", message)

    def test_xf_hidden_count_excludes_headers(self):
        for n in range(30):
            self.entry(f"s-{n:03d}", 1, f"F{3300 + n} — " + "y" * 380, age=100 + n)
        message = self.off()
        shown = sum(1 for line in message.splitlines() if line.startswith("session "))
        hidden = int(re.search(r"\+(\d+) more task-list entries", message).group(1))
        self.assertEqual(shown + hidden, 30)

    def test_xf_a_future_dated_store_is_named_and_does_not_override(self):
        self.entry("recent-store", 1, "F3209 — real · waiting on YOU", age=60)
        self.entry("future-store", 1, "F3209 — future · waiting on YOU", age=-3600)
        message = self.off()
        self.assertIn("task store future-store skipped: modified in the future", message)
        self.assertIn("F3209 \\u2014 real", message)
        self.assertNotIn("future \\u00b7", message)

    def test_xf_order_is_by_entry_across_stores(self):
        self.entry("newer-store", 1, "F3210 — newest", age=60)
        self.entry("newer-store", 2, "F3211 — oldest", age=5000)
        self.entry("older-store", 1, "F3212 — middle", age=2500)
        lines = [line for line in self.off().splitlines() if line.startswith("session ")]
        self.assertEqual([l.split('"')[1][:5] for l in lines], ["F3210", "F3212", "F3211"])

    def test_xf_background_only_states_both_counts(self):
        self.entry("sess-a", 1, "F3213 — check running", owner="bg", bg_ref="pid 1")
        self.assertIn("Nothing was queued; 0 task-list entries wait on you, 1 background.",
                      self.off())


if __name__ == "__main__":
    unittest.main()
