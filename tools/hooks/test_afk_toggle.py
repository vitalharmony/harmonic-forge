"""harmonic-forge#1338: the `/afk` toggle (UserPromptSubmit) against a temporary HOME."""
import json
import os
import re
import signal
import tempfile
import threading
import time
import unittest
from pathlib import Path
from unittest import mock

import afk_toggle


def setUpModule() -> None:
    """Who sent the prompt is not under test here. A Claude session's own
    entrypoint would ask for a proof (harmonic-forge#2133)."""
    env = mock.patch.dict(os.environ)
    env.start()
    unittest.addModuleCleanup(env.stop)
    os.environ.pop("CLAUDE_CODE_ENTRYPOINT", None)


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

    def test_on_without_a_proof_is_refused_and_off_still_works(self):
        """harmonic-forge#2133: nothing shows a person sent it."""
        from batch_provenance import proof_folder  # noqa: PLC0415
        with mock.patch.dict(os.environ, {"CLAUDE_CODE_ENTRYPOINT": "cli", "CLAUDE_CODE_SESSION_ID": "s"}):
            self.assertIn("relaunch the session", self.typed("/afk on"))
            self.assertFalse(afk_toggle.state_path().exists())
            folder = proof_folder("s")
            folder.mkdir(parents=True)
            (folder / "1").write_text("/afk on")
            self.typed("/afk on")
            self.assertTrue(afk_toggle.state_path().exists())
            (folder / "1").unlink()
            self.assertIn("ON since", self.typed("/afk status"))
            self.typed("/afk off")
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
        self.assertEqual(message.splitlines()[1], afk_toggle.RERUN_SENTENCE)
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
        self.assertEqual(message.splitlines()[1], afk_toggle.RERUN_SENTENCE)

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
    """harmonic-forge#1794 reforge: `/afk off` lists the open `operator` and `bg`
    entries of every live session (Claude Code's `~/.claude/sessions/<pid>.json`,
    checked against a fake proc root) and of the typing session."""

    def setUp(self) -> None:
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)
        self.home = self.root / "home"
        self.proc = self.root / "proc"
        self.home.mkdir()
        self.proc.mkdir()
        # The suite runs inside lane sessions that inherit LANE: pin it.
        patcher = mock.patch.dict(os.environ, {"HOME": str(self.home), "LANE": "1"})
        patcher.start()
        self.addCleanup(patcher.stop)
        os.environ.pop("CLAUDE_CODE_TASK_LIST_ID", None)

    # -- fixture -------------------------------------------------------------
    def fake_proc(self, pid, start="5000", argv0="claude", environ=None, cwd="/w"):
        d = self.proc / str(pid)
        d.mkdir()
        fields = ["S", "1"] + ["0"] * 17 + [start] + ["0"] * 5
        (d / "stat").write_text(f"{pid} ({argv0}) " + " ".join(fields) + "\n")
        (d / "cmdline").write_bytes(argv0.encode() + b"\0--flag\0")
        (d / "status").write_text("Name:\tx\nPPid:\t1\n")
        env = {"HOME": "/h"} if environ is None else environ
        (d / "environ").write_bytes(b"".join(f"{k}={v}".encode() + b"\0" for k, v in env.items()))
        if cwd is not None:
            os.symlink(cwd, d / "cwd")

    def record(self, pid, sid, cwd="/w", start="5000", pid_field=None, home=None, omit_cwd=False):
        d = (home or self.home) / ".claude" / "sessions"
        d.mkdir(parents=True, exist_ok=True)
        rec = {"pid": pid if pid_field is None else pid_field, "sessionId": sid,
               "procStart": start, "kind": "interactive"}
        if not omit_cwd:
            rec["cwd"] = cwd
        (d / f"{pid}.json").write_text(json.dumps(rec))
        (d / f"{pid}.0a1b2c.key").write_text("k")

    def live(self, pid, sid, lane="1", cwd="/w", **kw):
        self.fake_proc(pid, environ={"LANE": lane} if lane else {"HOME": "/h"}, cwd=cwd)
        self.record(pid, sid, cwd=cwd, **kw)

    def task(self, sid, name, subject, status="pending", owner="operator", bg_ref=None,
             mtime=None, home=None):
        d = (home or self.home) / ".claude" / "tasks" / sid
        d.mkdir(parents=True, exist_ok=True)
        meta = {"owner": owner}
        if bg_ref is not None:
            meta["bg_ref"] = bg_ref
        path = d / f"{name}.json"
        path.write_text(json.dumps({"id": name, "subject": subject, "status": status,
                                    "metadata": meta}))
        if mtime is not None:
            os.utime(path, (mtime, mtime))
        return path

    def off(self, sid="me", cwd="/me"):
        return afk_toggle.toggle({"prompt": "/afk off", "session_id": sid, "cwd": cwd}, "cli",
                                 proc_root=str(self.proc))

    def queue_lines(self, n):
        d = afk_toggle.state_dir()
        d.mkdir(parents=True, exist_ok=True)
        afk_toggle.state_path().write_text("{}")
        with afk_toggle.queue_path().open("w") as fh:
            for i in range(n):
                fh.write(json.dumps({"cwd": "/q", "command": f"gh issue close {i}",
                                     "ts": "2026-12-09T00:00:00Z"}) + "\n")

    # -- cases ---------------------------------------------------------------
    def test_tc1_typing_session_entries_listed(self):
        self.task("me", "1", "F1 approve the plan")
        self.task("me", "2", "F2 merge the PR")
        message = self.off()
        self.assertEqual(message.splitlines()[0],
                         "afk is OFF. Nothing was queued; 2 task-list entries wait on you, "
                         "0 background (1 live sessions; 0 not read).")
        self.assertIn('Session me, lane 1, cwd "/me" (this session):', message)
        self.assertIn(f"  waiting on you: {json.dumps('F1 approve the plan')}", message)
        self.assertIn(f"  waiting on you: {json.dumps('F2 merge the PR')}", message)

    def test_tc2_dead_or_foreign_records_not_listed(self):
        self.task("orphan", "1", "F11 no record")
        self.fake_proc(101, start="5000")
        self.record(101, "badstart", start="4999")
        self.task("badstart", "1", "F12 start mismatch")
        self.fake_proc(102, argv0="python3")
        self.record(102, "notclaude")
        self.task("notclaude", "1", "F13 not claude")
        self.fake_proc(103)
        self.record(103, "wrongpid", pid_field=104)
        self.task("wrongpid", "1", "F14 pid field differs")
        message = self.off()
        for subject in ("F11", "F12", "F13", "F14"):
            self.assertNotIn(subject, message)
        self.assertEqual(message, "afk is OFF. Nothing was queued.")

    def test_tc3_live_session_header_names_lane_and_cwd(self):
        self.live(201, "sesslane2xyz", lane="2", cwd="/w2")
        self.task("sesslane2xyz", "1", "H5 decide")
        self.live(202, "nolanesess", lane=None, cwd="/w3")
        self.task("nolanesess", "1", "H6 decide")
        message = self.off()
        self.assertIn('Session sesslane, lane 2, cwd "/w2":\n  waiting on you: "H5 decide"', message)
        self.assertIn('Session nolanese, lane none, cwd "/w3":\n  waiting on you: "H6 decide"', message)

    def test_tc4_completed_entry_not_listed(self):
        self.task("me", "1", "F20 done already", status="completed")
        self.task("me", "2", "F21 still open")
        message = self.off()
        self.assertNotIn("F20", message)
        self.assertIn("F21 still open", message)

    def test_tc5_background_entry_listed_with_bg_ref(self):
        self.task("me", "1", "F30 check running", owner="bg", bg_ref="bash:abc123")
        message = self.off()
        self.assertIn('Background, check:\n  Session me, lane 1: "F30 check running"; '
                      'bg_ref: "bash:abc123"', message)
        self.assertIn("0 task-list entries wait on you, 1 background (1 live sessions; 0 not read)",
                      message.splitlines()[0])

    def test_tc6_operator_entry_never_deduped_by_issue_key(self):
        self.live(301, "sessiona", lane="1", cwd="/a")
        self.live(302, "sessionb", lane="2", cwd="/b")
        self.task("sessiona", "1", "F1703 operator rules", mtime=1000)
        self.task("sessiona", "2", "F1703 lane 1 sibling", owner="lane1", mtime=3000)
        self.task("sessionb", "1", "F1703 lane 2 work", owner="lane1", mtime=4000)
        message = self.off()
        self.assertIn('  waiting on you: "F1703 operator rules"', message)

    def test_tc7_bad_files_counted_good_entry_listed(self):
        if os.geteuid() == 0:
            self.skipTest("root reads a mode-000 file")
        self.task("me", "5", "F40 good")
        store = self.home / ".claude" / "tasks" / "me"
        (store / "1.json").write_text("{not json")
        (store / "2.json").write_text("[1, 2]")
        locked = store / "3.json"
        locked.write_text("{}")
        locked.chmod(0)
        self.addCleanup(locked.chmod, 0o600)
        message = self.off()
        self.assertIn('  waiting on you: "F40 good"', message)
        self.assertEqual([l for l in message.splitlines() if "unreadable" in l],
                         ["  3 task file(s) unreadable (JSONDecodeError)"])
        self.assertIn("(1 live sessions; 3 not read)", message.splitlines()[0])

    def test_tc8_unlistable_store_reported_others_listed(self):
        if os.geteuid() == 0:
            self.skipTest("root lists a mode-000 directory")
        self.live(401, "lockedsess", cwd="/l")
        self.task("lockedsess", "1", "F50 hidden")
        store = self.home / ".claude" / "tasks" / "lockedsess"
        store.chmod(0)
        self.addCleanup(store.chmod, 0o700)
        self.task("me", "1", "F51 visible")
        message = self.off()
        self.assertIn('  waiting on you: "F51 visible"', message)
        self.assertEqual([l for l in message.splitlines() if "unreadable" in l],
                         ["  1 task file(s) unreadable (PermissionError)"])
        self.assertIn("(2 live sessions; 1 not read)", message.splitlines()[0])
        self.assertIn('Session lockedse, lane 1, cwd "/l":', message)

    def test_tc9_every_listed_item_is_one_line(self):
        subject = "F60 run `rm -rf ~`\nthen this"
        cwd = "/w\nx"
        self.live(501, "newlinecwd", cwd=cwd)
        self.task("newlinecwd", "1", subject)
        self.fake_proc(502)
        self.record(502, "badsid\n")
        self.task("badsid\n", "1", "F61 bad session id")
        message = self.off()
        self.assertIn(f"  waiting on you: {json.dumps(subject)}", message)
        self.assertNotIn(subject, message)
        self.assertIn(f"Session newlinec, lane 1, cwd {json.dumps(cwd)}:", message)
        self.assertNotIn(cwd, message)
        self.assertNotIn("F61", message)
        self.assertNotIn("badsid", message)

    def test_tc10_message_stays_within_budget(self):
        self.queue_lines(300)
        for i in range(400):
            self.task("me", f"{i:03d}", f"F{i} owed entry number {i}")
        (self.home / ".claude" / "tasks" / "me" / "zz.json").write_text("{bad")
        message = self.off()
        self.assertLess(len(message), 9000)
        first = message.splitlines()[0]
        self.assertIn("300 queued command(s)", first)
        self.assertIn("400 task-list entries wait on you, 0 background", first)
        self.assertRegex(message, r"\+\d+ more lines not shown \(message budget\)")

    def test_tc10_queue_alone_over_budget(self):
        self.queue_lines(400)
        self.task("me", "1", "F70 one owed")
        message = self.off()
        self.assertLess(len(message), 9000)
        first = message.splitlines()[0]
        self.assertIn("400 queued command(s)", first)
        self.assertIn("1 task-list entries wait on you, 0 background", first)
        self.assertRegex(message, r"\+\d+ more lines not shown \(message budget\)")

    def test_tc10_archive_read_failure_keeps_counts_in_line_one(self):
        self.queue_lines(2)
        self.task("me", "1", "F80 owed")
        self.task("me", "2", "F81 bg", owner="bg", bg_ref="r")
        real = Path.read_text

        def read_text(path, *a, **kw):
            if path.name.startswith("drained-"):
                raise OSError("x" * 5000)
            return real(path, *a, **kw)

        with mock.patch.object(Path, "read_text", read_text):
            message = self.off()
        first = message.splitlines()[0]
        self.assertLessEqual(len(first), 400)
        self.assertTrue(first.startswith("afk is OFF; 1 task-list entries wait on you, "
                                         "1 background (1 live sessions; 0 not read); queue archived to "))

    def test_tc11_listed_newest_first(self):
        self.task("me", "a", "F91 newest", mtime=3000)
        self.task("me", "b", "F92 oldest", mtime=1000)
        self.task("me", "c", "F93 middle", mtime=2000)
        lines = [l for l in self.off().splitlines() if l.startswith("  waiting on you:")]
        self.assertEqual(lines, ['  waiting on you: "F91 newest"', '  waiting on you: "F93 middle"',
                                 '  waiting on you: "F92 oldest"'])

    def test_tc12_home_read_at_call_time(self):
        import importlib  # noqa: PLC0415
        import tasklist_owed  # noqa: PLC0415
        sentinel = self.root / "sentinel"
        self.fake_proc(601)
        self.record(601, "sentsess", home=sentinel)
        self.task("sentsess", "1", "SENTINEL via sessions", home=sentinel)
        self.task("tempsess", "1", "SENTINEL via tasks", home=sentinel)
        self.record(601, "tempsess")
        self.task("tempsess", "1", "F100 temp home entry")
        self.addCleanup(importlib.reload, afk_toggle)
        with mock.patch.dict(os.environ, {"HOME": str(sentinel)}):
            importlib.reload(afk_toggle)
        with mock.patch.object(tasklist_owed, "TASKS_DIR", sentinel / ".claude" / "tasks"):
            message = afk_toggle._off({"session_id": "me", "cwd": "/me"}, str(self.proc))
        self.assertNotIn("SENTINEL", message)
        self.assertIn('  waiting on you: "F100 temp home entry"', message)

    def test_tc13_late_failure_still_reports_off(self):
        self.queue_lines(1)
        with mock.patch.object(afk_toggle, "_clamp", side_effect=RuntimeError("late")):
            message = self.off()
        archive = sorted(afk_toggle.state_dir().glob("drained-*.jsonl"))[0]
        self.assertTrue(message.startswith(
            "afk is OFF. The message could not be built (RuntimeError)."))
        self.assertIn(f"Queue archived to {json.dumps(str(archive))}.", message)
        self.assertFalse(afk_toggle.state_path().exists())

    def test_tc14_state_off_and_queue_drained_before_listing(self):
        self.queue_lines(2)
        seen = []

        def listing(*a, **kw):
            seen.append((afk_toggle.state_path().exists(), afk_toggle.queue_path().exists()))
            raise TimeoutError

        with mock.patch.object(afk_toggle, "_owed_listing", listing):
            message = self.off()
        self.assertEqual(seen, [(False, False)])
        self.assertFalse(afk_toggle.state_path().exists())
        self.assertEqual(len(list(afk_toggle.state_dir().glob("drained-*.jsonl"))), 1)
        self.assertIn("gh issue close 0", message)
        self.assertIn("gh issue close 1", message)
        first = message.splitlines()[0]
        self.assertTrue(first.startswith("afk is OFF"))
        self.assertIn("task lists not read (TimeoutError)", first)

    def test_tc15_record_with_no_cwd_reads_null(self):
        self.fake_proc(701, environ={"LANE": "2"}, cwd=None)
        self.record(701, "nocwdsess", omit_cwd=True)
        self.task("nocwdsess", "1", "F110 no cwd")
        self.live(702, "w1session", lane="2", cwd="/w1")
        self.task("w1session", "1", "F111 w1")
        message = self.off()
        null = message.index('Session nocwdses, lane 2, cwd null:\n  waiting on you: "F110 no cwd"')
        w1 = message.index('Session w1sessio, lane 2, cwd "/w1":\n  waiting on you: "F111 w1"')
        self.assertLess(null, w1)

    def test_record_with_no_cwd_reads_proc_cwd(self):
        self.fake_proc(703, environ={"LANE": "2"}, cwd="/from-proc")
        self.record(703, "proccwdsess", omit_cwd=True)
        self.task("proccwdsess", "1", "F112 proc cwd")
        self.assertIn('Session proccwds, lane 2, cwd "/from-proc":', self.off())

    def test_tc16_shared_task_list_not_read(self):
        self.fake_proc(801, environ={"LANE": "1", "CLAUDE_CODE_TASK_LIST_ID": "x"})
        self.record(801, "sharedsess")
        self.task("sharedsess", "1", "F120 in session store")
        message = self.off()
        self.assertNotIn("F120", message)
        group = message.split("Session sharedse, lane 1, cwd \"/w\":\n", 1)[1].splitlines()
        self.assertEqual(group, ["  shared task list (CLAUDE_CODE_TASK_LIST_ID) not read"])
        self.task("me", "1", "F121 typing store")
        with mock.patch.dict(os.environ, {"CLAUDE_CODE_TASK_LIST_ID": "x"}):
            message = self.off()
        self.assertNotIn("F121", message)
        group = message.split('Session me, lane 1, cwd "/me" (this session):\n', 1)[1].splitlines()
        self.assertEqual(group[0], "  shared task list (CLAUDE_CODE_TASK_LIST_ID) not read")
        self.assertIn("(2 live sessions; 2 not read)", message.splitlines()[0])

    def test_tc17_still_on_lists_nothing(self):
        self.queue_lines(1)
        self.task("me", "1", "F130 owed")
        real = Path.unlink

        def unlink(path, *a, **kw):
            if path == afk_toggle.state_path():
                raise PermissionError("no")
            return real(path, *a, **kw)

        with mock.patch.object(Path, "unlink", unlink), \
                mock.patch.object(afk_toggle, "_owed_listing") as listing:
            message = self.off()
        self.assertTrue(message.startswith("afk is STILL ON"))
        listing.assert_not_called()
        self.assertNotIn("F130", message)

    def test_tc18_headless_off_unchanged(self):
        self.queue_lines(1)
        self.task("me", "1", "F140 owed")
        message = afk_toggle.toggle({"prompt": "/afk off", "session_id": "me"}, "sdk-py",
                                    proc_root=str(self.proc))
        self.assertEqual(message, "afk is OFF. The queue was left in place for an interactive "
                                  "`/afk off` (this entrypoint is not one an operator types into).")

    # -- pass-1 findings (harmonic-forge#1794 reforge) ------------------------
    def test_long_queued_command_never_clipped(self):
        command = "gh issue close 7 --comment \"" + "x" * 600 + "\" 2>&1 | tail -2"
        afk_toggle.state_dir().mkdir(parents=True, exist_ok=True)
        afk_toggle.state_path().write_text("{}")
        afk_toggle.queue_path().write_text(json.dumps({"cwd": "/q", "command": command}) + "\n")
        message = self.off()
        self.assertIn(f"command: {json.dumps(command)}", message)
        self.assertNotIn("…", message)

    def test_queue_cut_whole_with_archive_pointer(self):
        afk_toggle.state_dir().mkdir(parents=True, exist_ok=True)
        afk_toggle.state_path().write_text("{}")
        commands = [f"gh issue close {i} --comment \"" + str(i) * 2000 + "\"" for i in range(6)]
        with afk_toggle.queue_path().open("w") as fh:
            fh.write("\n")  # a blank line: archive line numbers differ from command numbers
            for command in commands:
                fh.write(json.dumps({"cwd": "/q", "command": command}) + "\n")
        message = self.off()
        self.assertLess(len(message), 9000)
        self.assertNotIn("…", message)
        archive = min(afk_toggle.state_dir().glob("drained-*.jsonl"))
        shown = [l for l in message.splitlines() if l[:1].isdigit()]
        self.assertTrue(shown)
        for line in shown:
            n = int(line.split(".", 1)[0])
            self.assertTrue(line.endswith(f"command: {json.dumps(commands[n - 1])}"), line[:80])
        match = re.search(r"^\+(\d+) queued command\(s\) not shown \(message budget\), from number "
                          r"(\d+) at line (\d+) of (\".*\"); read them there\.$", message, re.MULTILINE)
        self.assertIsNotNone(match, message[-400:])
        count, number, lineno, path = (int(match[1]), int(match[2]), int(match[3]),
                                       json.loads(match[4]))
        self.assertEqual(path, str(archive))
        self.assertEqual(count + len(shown), 6)
        self.assertEqual(number, len(shown) + 1)
        self.assertEqual(json.loads(archive.read_text().splitlines()[lineno - 1])["command"],
                         commands[number - 1])
        self.assertEqual(message.splitlines()[1], afk_toggle.RERUN_SENTENCE)

    def test_one_queued_command_over_budget_is_omitted_whole(self):
        command = "gh issue close 1 --comment \"" + "y" * 10000 + "\""
        afk_toggle.state_dir().mkdir(parents=True, exist_ok=True)
        afk_toggle.state_path().write_text("{}")
        afk_toggle.queue_path().write_text(json.dumps({"cwd": "/q", "command": command}) + "\n")
        message = self.off()
        self.assertLess(len(message), 9000)
        self.assertNotIn("yyyy", message)
        self.assertIn("+1 queued command(s) not shown (message budget), from number 1 at line 1 of ",
                      message)

    def test_unreadable_environ_named_not_read(self):
        self.fake_proc(951, environ={"LANE": "2"})
        (self.proc / "951" / "environ").unlink()
        self.record(951, "envunreadable")
        self.task("envunreadable", "1", "F150 stale per-session entry")
        message = self.off()
        self.assertNotIn("F150", message)
        group = message.split('Session envunrea, lane ?, cwd "/w":\n', 1)[1].splitlines()
        self.assertEqual(group, [("  environment unreadable, so the task list mode is unknown; "
                                  "not read")])
        self.assertIn("0 task-list entries wait on you, 0 background (2 live sessions; 1 not read)",
                      message.splitlines()[0])

    def test_typing_session_also_live_listed_once(self):
        self.live(901, "me", lane="1", cwd="/me")
        self.task("me", "1", "F1 approve")
        message = self.off()
        self.assertEqual(message.count('waiting on you: "F1 approve"'), 1, message)
        self.assertEqual(message.count("Session me,"), 1, message)
        self.assertIn("1 task-list entries wait on you, 0 background (1 live sessions; 0 not read)",
                      message.splitlines()[0])

    def test_two_operator_entries_same_issue_key_both_listed(self):
        self.task("me", "1", "F1703 rule A")
        self.task("me", "2", "F1703 rule B")
        message = self.off()
        self.assertIn('  waiting on you: "F1703 rule A"', message)
        self.assertIn('  waiting on you: "F1703 rule B"', message)
        self.assertIn("2 task-list entries wait on you", message.splitlines()[0])

    def test_background_check_group_follows_every_operator_entry(self):
        self.task("me", "1", "F1 bg newest", owner="bg", bg_ref="r1", mtime=3000)
        self.task("me", "2", "F2 op oldest", mtime=1000)
        self.live(902, "othersession", lane="2", cwd="/o")
        self.task("othersession", "1", "F3 op other", mtime=500)
        self.task("othersession", "2", "F4 bg other", owner="bg", bg_ref="r2", mtime=4000)
        lines = self.off().splitlines()[1:]
        self.assertEqual(lines, [
            'Session me, lane 1, cwd "/me" (this session):',
            '  waiting on you: "F2 op oldest"',
            'Session otherses, lane 2, cwd "/o":',
            '  waiting on you: "F3 op other"',
            "Background, check:",
            '  Session me, lane 1: "F1 bg newest"; bg_ref: "r1"',
            '  Session otherses, lane 2: "F4 bg other"; bg_ref: "r2"',
        ])

    def test_unreadable_registry_record_named(self):
        self.fake_proc(903)
        d = self.home / ".claude" / "sessions"
        d.mkdir(parents=True)
        (d / "903.json").write_text("{bad")
        self.task("me", "1", "F5 owed")
        message = self.off()
        self.assertEqual(message.splitlines()[1], "1 live-session records unreadable")
        self.assertIn("(1 live sessions; 1 not read)", message.splitlines()[0])
        self.assertIn('  waiting on you: "F5 owed"', message)

    def test_unlistable_registry_named_typing_session_still_read(self):
        if os.geteuid() == 0:
            self.skipTest("root lists a mode-000 directory")
        d = self.home / ".claude" / "sessions"
        d.mkdir(parents=True)
        d.chmod(0)
        self.addCleanup(d.chmod, 0o700)
        self.task("me", "1", "F6 owed")
        message = self.off()
        self.assertEqual(message.splitlines()[1], "live sessions not read (PermissionError)")
        self.assertIn("(1 live sessions; 1 not read)", message.splitlines()[0])
        self.assertIn('  waiting on you: "F6 owed"', message)

    def test_typing_session_id_validated(self):
        self.task("../evil", "1", "F9 traversal")
        self.assertEqual(self.off(sid="../evil"), "afk is OFF. Nothing was queued.")

    def test_empty_archive_head_keeps_counts(self):
        afk_toggle.state_dir().mkdir(parents=True, exist_ok=True)
        afk_toggle.state_path().write_text("{}")
        afk_toggle.queue_path().write_text("")
        self.task("me", "1", "F3 owed")
        first = self.off().splitlines()[0]
        archive = min(afk_toggle.state_dir().glob("drained-*.jsonl"))
        self.assertEqual(first, "afk is OFF. Nothing was queued; 1 task-list entries wait on you, "
                                f"0 background (1 live sessions; 0 not read) (empty archive {archive}).")

    def test_archive_failure_head_keeps_counts(self):
        self.queue_lines(1)
        self.task("me", "1", "F4 owed")
        with mock.patch.object(afk_toggle.os, "replace", side_effect=OSError("nope")):
            message = self.off()
        first = message.splitlines()[0]
        self.assertTrue(first.startswith("afk is OFF; 1 task-list entries wait on you, 0 background "
                                         "(1 live sessions; 0 not read); the queue could not be archived "
                                         "(OSError)."), first)

    def test_class_a_line_one_keeps_every_count_under_many_failures_and_a_long_queue(self):
        """Sticky-wicket class A: failure detail is cut like any line, never line 1's counts."""
        for i in range(50):
            self.fake_proc(2000 + i, environ={"LANE": "2"})
            (self.proc / str(2000 + i) / "environ").unlink()
            self.record(2000 + i, f"envfail{i:03d}")
        self.task("me", "1", "F1 owed")
        afk_toggle.state_dir().mkdir(parents=True, exist_ok=True)
        afk_toggle.state_path().write_text("{}")
        afk_toggle.queue_path().write_text(json.dumps({"cwd": "/q", "command": "z" * 9000}) + "\n")
        message = self.off()
        self.assertLess(len(message), 9000)
        first = message.splitlines()[0]
        self.assertTrue(first.startswith("afk is OFF. 1 queued command(s), every workspace; "
                                         "1 task-list entries wait on you, 0 background "
                                         "(51 live sessions; 50 not read) (archived to "), first)
        self.assertIn("+1 queued command(s) not shown (message budget)", message)
        self.assertRegex(message, r"\+\d+ more lines not shown \(message budget\)")

    def test_long_archive_path_keeps_counts_in_line_one(self):
        deep = self.home / ("d" * 200) / ("e" * 200)
        deep.mkdir(parents=True)
        self.task("me", "1", "F7 owed", home=deep)
        with mock.patch.dict(os.environ, {"HOME": str(deep)}):
            self.queue_lines(1)
            message = self.off()
        first = message.splitlines()[0]
        self.assertLessEqual(len(first), 400)
        self.assertIn("1 task-list entries wait on you, 0 background (1 live sessions; 0 not read)",
                      first)

    def test_symlinked_store_and_task_file_not_followed(self):
        outside = self.root / "outside"
        outside.mkdir()
        (outside / "1.json").write_text(json.dumps({"subject": "OUTSIDE entry", "status": "pending",
                                                    "metadata": {"owner": "operator"}}))
        tasks = self.home / ".claude" / "tasks"
        tasks.mkdir(parents=True)
        os.symlink(outside, tasks / "linkedsess")
        self.live(904, "linkedsess", cwd="/s")
        self.task("me", "1", "F8 real entry")
        os.symlink(outside / "1.json", tasks / "me" / "9.json")
        message = self.off()
        self.assertNotIn("OUTSIDE", message)
        self.assertIn('  waiting on you: "F8 real entry"', message)
        self.assertEqual([l for l in message.splitlines() if "unreadable" in l],
                         ["  1 task file(s) unreadable (symlink not followed)"] * 2)
        self.assertIn("(2 live sessions; 2 not read)", message.splitlines()[0])


    # -- sticky-wicket PATCH (harmonic-forge#1794): class B and test pins -------
    def test_class_b_every_malformed_shape_counted_never_dropped(self):
        """Each malformed record or entry lands in line 1's `not read`; the healthy
        session still lists; nothing from the malformed input is listed."""
        self.live(990, "healthysess", lane="2", cwd="/h")
        self.task("healthysess", "1", "HEALTHY owed")
        self.fake_proc(991)
        self.task("brokensess", "1", "BROKEN owed")
        good = {"pid": 991, "sessionId": "brokensess", "procStart": "5000", "cwd": "/b"}
        records = {
            "no pid": {k: v for k, v in good.items() if k != "pid"},
            "no procStart": {k: v for k, v in good.items() if k != "procStart"},
            "no sessionId": {k: v for k, v in good.items() if k != "sessionId"},
            "pid as str": dict(good, pid="991"),
            "pid as bool": dict(good, pid=True),
            "procStart as int": dict(good, procStart=5000),
            "sessionId with a slash": dict(good, sessionId="broken/sess"),
            "sessionId as int": dict(good, sessionId=7),
            "list record": [],
            "string record": "x",
        }
        texts = {name: json.dumps(rec) for name, rec in records.items()}
        texts["not json"] = "{bad"
        texts["deep record"] = "[" * 100000 + "]" * 100000
        texts["RuntimeError"] = '{"RAISE": 1}'
        registry = self.home / ".claude" / "sessions" / "991.json"
        entries = {
            "status list": {"status": [], "metadata": {"owner": "operator"}},
            "status null": {"status": None, "metadata": {"owner": "operator"}},
            "status absent": {"metadata": {"owner": "operator"}},
            "metadata str": {"status": "pending", "metadata": "operator"},
            "metadata null": {"status": "pending", "metadata": None},
            "owner int": {"status": "pending", "metadata": {"owner": 5}},
            "owner null": {"status": "pending", "metadata": {"owner": None}},
            "owner list": {"status": "in_progress", "metadata": {"owner": ["operator"]}},
            "non-dict file": [{"status": "pending"}],
        }
        store_texts = {name: json.dumps(dict(e, subject="MALFORMED") if isinstance(e, dict) else e)
                       for name, e in entries.items()}
        store_texts["deep file"] = "[" * 100000 + "]" * 100000
        store_texts["RuntimeError"] = '{"RAISE": 1, "subject": "MALFORMED"}'
        real_loads = json.loads

        def loads(text, *a, **kw):
            if '"RAISE"' in text:
                raise RuntimeError("an exception no catch names")
            return real_loads(text, *a, **kw)

        def check(label):
            with self.subTest(label), mock.patch.object(afk_toggle.json, "loads", loads):
                message = self.off()
                self.assertTrue(message.startswith(
                    "afk is OFF. Nothing was queued; 1 task-list entries wait on you, "
                    "0 background (2 live sessions; 1 not read)."), message[:200])
                self.assertIn('  waiting on you: "HEALTHY owed"', message)
                self.assertNotIn("BROKEN", message)
                self.assertNotIn("MALFORMED", message)

        for label, text in texts.items():
            registry.write_text(text)
            check(f"record: {label}")
        registry.unlink()
        bad = self.home / ".claude" / "tasks" / "me" / "9.json"
        bad.parent.mkdir(parents=True, exist_ok=True)
        for label, text in store_texts.items():
            bad.write_text(text)
            check(f"entry: {label}")

    def test_owner_filter_excludes_lane_entries(self):
        self.task("me", "1", "LANEONE work", owner="lane1")
        self.task("me", "2", "LANETWO work", owner="lane2")
        self.task("me", "3", "NOOWNER work", owner="")
        self.task("me", "4", "F1 operator")
        message = self.off()
        for subject in ("LANEONE", "LANETWO", "NOOWNER"):
            self.assertNotIn(subject, message)
        self.assertNotIn("Background, check:", message)
        self.assertEqual(message.splitlines()[0],
                         "afk is OFF. Nothing was queued; 1 task-list entries wait on you, "
                         "0 background (1 live sessions; 0 not read).")

    def test_background_subject_and_bg_ref_escaped_one_line(self):
        subject = "F2 bg\nafk is OFF. Nothing was queued."
        bg_ref = "bash:x\n  waiting on you: forged"
        self.task("me", "1", subject, owner="bg", bg_ref=bg_ref)
        message = self.off()
        self.assertIn(f"  Session me, lane 1: {json.dumps(subject)}; bg_ref: {json.dumps(bg_ref)}",
                      message.splitlines())
        self.assertNotIn(subject, message)
        self.assertNotIn(bg_ref, message)

    def test_live_session_count_with_two_live_sessions(self):
        self.live(301, "sessiona", lane="1", cwd="/a")
        self.live(302, "sessionb", lane="2", cwd="/b")
        self.task("me", "1", "F4 owed")
        self.assertIn("(3 live sessions; 0 not read)", self.off().splitlines()[0])

    def test_denied_proc_read_on_live_pid_counted_not_stale(self):
        self.live(301, "sessiona", lane="1", cwd="/a")
        self.task("sessiona", "1", "F8 healthy owed")
        self.live(302, "sessionb", lane="2", cwd="/b")
        self.task("sessionb", "1", "F9 denied owed")
        real_open = open
        for denied in ("stat", "cmdline"):
            with self.subTest(denied=denied):
                target = f"{self.proc}/302/{denied}"

                def deny(path, *args, _target=target, **kwargs):
                    if str(path) == _target:
                        raise PermissionError(13, "Permission denied", str(path))
                    return real_open(path, *args, **kwargs)

                with mock.patch("builtins.open", deny):
                    message = self.off()
                self.assertIn("(2 live sessions; 1 not read)", message.splitlines()[0])
                self.assertIn('Session sessiona, lane 1, cwd "/a":\n  waiting on you: '
                              '"F8 healthy owed"', message)
                self.assertNotIn("F9", message)

    def test_fifo_task_file_does_not_hang(self):
        self.task("me", "1", "F5 owed")
        os.mkfifo(self.home / ".claude" / "tasks" / "me" / "2.json")

        def hung(*_):
            raise TimeoutError("the /afk off hook blocked on the FIFO")

        previous = signal.signal(signal.SIGALRM, hung)
        self.addCleanup(signal.signal, signal.SIGALRM, previous)
        signal.alarm(5)
        try:
            message = self.off()
        finally:
            signal.alarm(0)
        self.assertIn('  waiting on you: "F5 owed"', message)
        self.assertIn("  1 task file(s) unreadable (OSError)", message.splitlines())
        self.assertIn("(1 live sessions; 1 not read)", message.splitlines()[0])

    def test_non_dict_registry_record_counted(self):
        self.fake_proc(903)
        d = self.home / ".claude" / "sessions"
        d.mkdir(parents=True)
        (d / "903.json").write_text("[]")
        self.task("me", "1", "F6 owed")
        message = self.off()
        self.assertIn('  waiting on you: "F6 owed"', message)
        self.assertIn("(1 live sessions; 1 not read)", message.splitlines()[0])

    def test_typing_session_lane_label(self):
        self.task("me", "1", "F7 owed")
        for lane, label in ((None, "none"), ("l1", "1")):
            with self.subTest(lane=lane):
                if lane is None:
                    os.environ.pop("LANE")
                else:
                    os.environ["LANE"] = lane
                self.assertIn(f'Session me, lane {label}, cwd "/me" (this session):', self.off())


if __name__ == "__main__":
    unittest.main()
