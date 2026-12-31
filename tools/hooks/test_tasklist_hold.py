#!/usr/bin/env python3
"""harmonic-forge#1126 — a lane's task list holds one entry per issue until it closes.

Every test points `tasklist_owed.OWED_DIR` and `tasklist_owed.TASKS_DIR` at a
temp directory and sets `LANE`, so nothing here
reads or writes the real stores.
"""
from __future__ import annotations

import ast
import io
import json
import os
import re
import shutil
import subprocess
import sys
import tempfile
import time
import unittest
from contextlib import redirect_stdout
from pathlib import Path
from unittest import mock

HOOKS = Path(__file__).resolve().parent
ROOT = HOOKS.parents[1]
sys.path.insert(0, str(HOOKS))

import tasklist_hold as hold
import tasklist_owed as owed

SESSION = "sess-1126"
REAL_FUTURE_MILESTONE = hold.future_milestone


class Base(unittest.TestCase):
    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp())
        self.addCleanup(shutil.rmtree, self.tmp, True)
        for target, name, sub in ((owed, "OWED_DIR", "owed"), (owed, "TASKS_DIR", "tasks")):
            patcher = mock.patch.object(target, name, self.tmp / sub)
            patcher.start()
            self.addCleanup(patcher.stop)
        env = mock.patch.dict(os.environ, {"LANE": "1"})
        env.start()
        self.addCleanup(env.stop)
        self.tasks = self.tmp / "tasks" / SESSION
        self.tasks.mkdir(parents=True)
        # harmonic-forge#2000: no existing test reads a milestone from GitHub.
        future = mock.patch.object(hold, "future_milestone", return_value=None)
        self.future = future.start()
        self.addCleanup(future.stop)

    def entry(self, task_id, subject, status="in_progress", mtime=None, owner="lane1"):
        path = self.tasks / f"{task_id}.json"
        data = {"id": str(task_id), "subject": subject, "status": status,
                "blocks": [], "blockedBy": []}
        if owner is not None:  # harmonic-forge#1477: entries carry metadata.owner
            data["metadata"] = {"owner": owner}
        path.write_text(json.dumps(data))
        if mtime is not None:
            os.utime(path, (mtime, mtime))
        return path

    def update(self, task_id, status, **extra):
        return {"hook_event_name": "PreToolUse", "tool_name": "TaskUpdate", "session_id": SESSION,
                "tool_input": {"taskId": str(task_id), "status": status, **extra}}

    def stop(self, **extra):
        return {"hook_event_name": "Stop", "session_id": SESSION, **extra}

    def closed(self, value):
        return mock.patch.object(hold, "issue_closed", return_value=value)


class PreToolUse(Base):
    def test_completing_only_entry_of_open_issue_is_denied(self):
        self.entry(1, "H2463 — L2D posted · waiting on Lane 1 review", status="pending")
        with self.closed(False):
            verdict, reason = hold.pretooluse_decide(self.update(1, "completed"))
        self.assertEqual(verdict, "deny")
        self.assertIn("H2463", reason)
        self.assertIn(hold.SHAPE, reason)

    def test_deleting_only_entry_of_open_issue_is_denied(self):
        self.entry(1, "F12 — handoff posted · waiting on Lane 2 implement")
        with self.closed(False):
            self.assertEqual(hold.pretooluse_decide(self.update(1, "deleted"))[0], "deny")

    def test_sibling_open_entry_allows(self):
        self.entry(1, "H2463 — read thread")
        self.entry(2, "H2463 — review L2D")
        with self.closed(False):
            self.assertEqual(hold.pretooluse_decide(self.update(1, "completed"))[0], "allow")

    def test_parallel_completion_of_both_siblings_keeps_one(self):
        """Epoch 3 pass 2 (survivor 1): the second of two parallel completions
        sees the first as pending, not as the survivor."""
        self.entry(1, "H2463 — read thread")
        self.entry(2, "H2463 — review L2D")
        with self.closed(False):
            self.assertEqual(hold.pretooluse_decide(self.update(1, "completed"))[0], "allow")
            # Claude Code has not yet written entry 1's completion.
            verdict, reason = hold.pretooluse_decide(self.update(2, "completed"))
        self.assertEqual(verdict, "deny")
        self.assertIn("parallel", reason)

    def test_a_pending_removal_never_expires_until_it_reports(self):
        """Pass 1 (cross-family): a removal held past any TTL still counts."""
        self.entry(1, "H2463 — read thread")
        self.entry(2, "H2463 — review L2D")
        with self.closed(False):
            hold.pretooluse_decide(self.update(1, "completed"))
            old = time.time() - 3600
            os.utime(owed.OWED_DIR / SESSION / ".pending" / "1", (old, old))
            self.assertEqual(hold.pretooluse_decide(self.update(2, "completed"))[0], "deny")
            # A failed update reports back and ends the pending removal.
            payload = {"hook_event_name": "PostToolUseFailure", "tool_name": "TaskUpdate",
                       "session_id": SESSION, "tool_input": {"taskId": "1",
                                                             "status": "completed"}}
            with mock.patch.object(sys, "stdin", io.StringIO(json.dumps(payload))):
                hold.main()
            self.assertEqual(hold.pretooluse_decide(self.update(2, "completed"))[0], "allow")

    def test_a_non_removing_update_never_ends_a_pending_removal(self):
        """Pass 2 (fail-direction): A1 completes A, A2 edits A's description in
        the same batch and reports first; S must still see A as pending."""
        self.entry(1, "H9 — read thread")
        self.entry(2, "H9 — review")
        with self.closed(False):
            self.assertEqual(hold.pretooluse_decide(self.update(1, "completed"))[0], "allow")
            for event in ("PostToolUse", "PostToolUseFailure"):
                payload = {"hook_event_name": event, "tool_name": "TaskUpdate",
                           "session_id": SESSION, "tool_input": {"taskId": "1",
                                                                 "description": "x"}}
                with mock.patch.object(sys, "stdin", io.StringIO(json.dumps(payload))):
                    hold.main()
            self.assertEqual(hold.pretooluse_decide(self.update(2, "completed"))[0], "deny")

    def test_a_rename_away_ends_its_own_pending_record(self):
        """Post-verdict (codex): a sibling-allowed rename away reports back as a
        subject change, and must not leave the key's removals denied forever."""
        self.entry(1, "H9 — read thread")
        self.entry(2, "H9 — review")
        self.entry(3, "H9 — triage")
        with self.closed(False):
            self.assertEqual(hold.pretooluse_decide(
                self.update(1, None, subject="F1 — other work"))[0], "allow")
            self.assertEqual(owed.pending_removals(SESSION), {"1"})
            self.entry(1, "F1 — other work")
            hold.posttooluse_decide({"hook_event_name": "PostToolUse", "tool_name": "TaskUpdate",
                                     "session_id": SESSION,
                                     "tool_input": {"taskId": "1", "subject": "F1 — other work"}})
            self.assertEqual(owed.pending_removals(SESSION), set())
            self.assertEqual(hold.pretooluse_decide(self.update(2, "completed"))[0], "allow")

    def test_an_unusable_lock_denies(self):
        self.entry(1, "H2463 — read thread")
        self.entry(2, "H2463 — review L2D")
        with self.closed(False), mock.patch.object(owed, "session_lock",
                                                   side_effect=OSError("ro")):
            self.assertEqual(hold.pretooluse_decide(self.update(1, "completed"))[0], "deny")

    def test_unkeyed_entry_and_status_change_allow(self):
        self.entry(1, "memory fold")
        self.entry(2, "H1 — review")
        self.assertEqual(hold.pretooluse_decide(self.update(1, "completed"))[0], "allow")
        self.assertEqual(hold.pretooluse_decide(self.update(2, "in_progress"))[0], "allow")

    def test_github_read_failure_denies(self):
        self.entry(1, "H2463 — closed")
        failed = subprocess.CompletedProcess([], 1, "", "HTTP 502")
        with mock.patch.object(hold.subprocess, "run", return_value=failed):
            verdict, reason = hold.pretooluse_decide(self.update(1, "completed"))
        self.assertEqual(verdict, "deny")
        self.assertIn("could not be read", reason)

    def test_vitalharmony_unreadable_deny_never_names_the_closed_rename(self):
        """harmonic-forge#1678 reforge pass 1: the closed-rename way out is for
        another account's key only. An F key whose read fails gets the plain
        deny, since its completion after a rename still needs a live read."""
        self.entry(1, "F1112 — drafting")
        failed = subprocess.CompletedProcess([], 1, "", "HTTP 502")
        with mock.patch.object(hold.subprocess, "run", return_value=failed):
            verdict, reason = hold.pretooluse_decide(self.update(1, "completed"))
        self.assertEqual(verdict, "deny")
        self.assertIn("could not be read", reason)
        # Post-verdict survivor (D111): main's whole deny, every clause.
        self.assertTrue(reason.startswith("F1112's state could not be read ("), reason)
        self.assertTrue(reason.endswith(
            f"), so its last task-list entry stays. Update it to \"{hold.SHAPE}\" instead."),
            reason)
        for text in ("F1112 — closed", "never infer", "harmonicarchitect"):
            self.assertNotIn(text, reason)

    def test_other_account_key_denies_naming_account(self):
        self.entry(1, "K65 — L2D posted")
        self.entry(2, "K65 — closed", status="completed")
        verdict, reason = hold.pretooluse_decide(self.update(1, "completed"))
        self.assertEqual(verdict, "deny")
        self.assertIn("harmonicarchitect", reason)

    def test_a_leasepal_key_is_another_accounts(self):
        """harmonic-forge#2033 AC2: a `P` key is never read under this login."""
        self.entry(1, "P9 — closed")
        self.entry(2, "P8 — L2D posted")
        with mock.patch.object(hold.subprocess, "run") as run:
            self.assertEqual(hold.pretooluse_decide(self.update(1, "completed"))[0], "allow")
            verdict, reason = hold.pretooluse_decide(self.update(2, "completed"))
        run.assert_not_called()
        self.assertEqual(verdict, "deny")
        self.assertIn("P8 is on the leasepal account", reason)
        self.assertIn('rename it to "P8 — closed"', reason)

    def test_other_account_unreadable_deny_names_the_closed_rename(self):
        """harmonic-forge#1678 (reforge, D74): the deny names the closed-subject
        rename, guarded, and never PARK; the rename and the completion after it
        are allowed."""
        self.entry(1, "D11 — drafting")
        verdict, reason = hold.pretooluse_decide(self.update(1, "completed"))
        self.assertEqual(verdict, "deny")
        self.assertIn("harmonicarchitect", reason)
        # Sticky-wicket PATCH (reforge pass 2): the whole appended sentence is
        # what AC1 delivers, so it is pinned exactly, every clause at once, and
        # main's text stays its unchanged prefix (AC1 still denies, AC3).
        self.assertTrue(reason.startswith("D11's state could not be read ("), reason)
        # Post-verdict survivor (D111): main's middle clause is pinned whole too.
        self.assertIn(
            f"), so its last task-list entry stays. Update it to \"{hold.SHAPE}\" instead. "
            "D11's state cannot be read here",
            reason)
        self.assertIn(
            "instead. D11's state cannot be read here, so rename it to \"D11 — closed\" "
            "only when the subject was never an issue (an operator decision ID shares the "
            "`D<N>` shape) or the operator has said D11 is closed, then complete it; never "
            "infer the close. Otherwise keep the entry updated.",
            reason)
        self.assertNotIn("PARK", reason)
        rename = self.update(1, None, subject="D11 — closed (not an issue)")
        self.assertEqual(hold.pretooluse_decide(rename), ("allow", ""))
        self.entry(1, "D11 — closed (not an issue)")
        with mock.patch.object(hold.subprocess, "run") as run:
            self.assertEqual(hold.pretooluse_decide(self.update(1, "completed"))[0], "allow")
        run.assert_not_called()

    def test_close_requires_closed_subject_before_completion(self):
        self.entry(1, "F1112 — merged 5a1b2c3, deployed · waiting on YOU: close")
        with self.closed(True):
            self.assertEqual(hold.pretooluse_decide(self.update(1, "completed"))[0], "deny")
            self.entry(1, "F1112 — closed (5a1b2c3)", status="pending")
            self.assertEqual(hold.pretooluse_decide(self.update(1, "completed"))[0], "allow")
            # Preclose pass 2 (G): renaming to "closed" in the completing call
            # never showed the close, so it is refused; the stored entry rules.
            self.entry(1, "F1112 — merged")
            payload = self.update(1, "completed", subject="F1112 — closed")
            self.assertEqual(hold.pretooluse_decide(payload)[0], "deny")

    def test_renaming_in_the_completing_call_keeps_the_hold(self):
        """Preclose pass 1: the key is the stored entry's, not the update's."""
        self.entry(1, "H2463 — L2D posted · waiting on Lane 1 review", status="pending")
        with self.closed(False):
            for subject in ("done", "H1 — closed"):
                payload = self.update(1, "completed", subject=subject)
                self.assertEqual(hold.pretooluse_decide(payload)[0], "deny", subject)

    def test_every_rename_and_complete_ordering_keeps_an_open_issue(self):
        """Reforge (pass 2: A, G, I): whatever order a session renames and
        completes in, an open issue's only entry cannot leave the list."""
        steps = {"rename-away": {"subject": "done"},
                 "rename-other-key": {"subject": "H1 — closed"},
                 "rename-closed": {"subject": "H2463 — closed"},
                 "complete": {"status": "completed"},
                 "delete": {"status": "deleted"}}
        with self.closed(False):
            for name, change in steps.items():
                for combined in (change, {**change, "status": "completed"}):
                    self.entry(1, "H2463 — L2D posted · waiting on Lane 1 review", status="pending")
                    payload = self.update(1, combined.get("status"), **{
                        k: v for k, v in combined.items() if k != "status"})
                    verdict = hold.pretooluse_decide(payload)[0]
                    keeps_key = (combined.get("subject", "H2463").startswith("H2463")
                                 and combined.get("status") is None)
                    with self.subTest(step=name, combined=combined):
                        self.assertEqual(verdict, "allow" if keeps_key else "deny")

    def test_closed_issue_leaves_only_after_the_close_is_shown(self):
        self.entry(1, "H2463 — merged abc · waiting on YOU: close")
        with self.closed(True):
            self.assertEqual(hold.pretooluse_decide(self.update(1, "completed"))[0], "deny")
            self.assertEqual(hold.pretooluse_decide(
                self.update(1, None, subject="H2463 — closed (abc)"))[0], "allow")
            self.entry(1, "H2463 — closed (abc)")
            self.assertEqual(hold.pretooluse_decide(self.update(1, "completed"))[0], "allow")

    def test_a_slow_read_denies_inside_the_hook_timeout(self):
        """Pass 2 (F): the read times out under the hook's 10 s and denies."""
        self.assertLess(hold.GH_TIMEOUT, 10)
        self.entry(1, "H2463 — L2D posted · waiting on Lane 1 review", status="pending")
        with mock.patch.object(hold.subprocess, "run",
                               side_effect=subprocess.TimeoutExpired("gh", hold.GH_TIMEOUT)):
            verdict, reason = hold.pretooluse_decide(self.update(1, "completed"))
        self.assertEqual(verdict, "deny")
        self.assertIn("could not be read", reason)

    def test_open_state_is_never_cached(self):
        """Preclose pass 1: a close is seen at once, not after the TTL."""
        open_, closed_ = (subprocess.CompletedProcess([], 0, f"{s}\n", "")
                          for s in ("open", "closed"))
        with mock.patch.object(hold.subprocess, "run", side_effect=[open_, closed_]) as run:
            self.assertFalse(hold.issue_closed("F1112"))
            self.assertTrue(hold.issue_closed("F1112"))
        self.assertEqual(run.call_count, 2)

    def test_closed_state_is_never_cached(self):
        """Reforge epoch 1: a reopen made anywhere is seen on the next read."""
        closed_, open_ = (subprocess.CompletedProcess([], 0, f"{s}\n", "")
                          for s in ("closed", "open"))
        self.entry(1, "F1112 — closed (abc)")
        with mock.patch.object(hold.subprocess, "run", side_effect=[closed_, open_]) as run:
            self.assertTrue(hold.issue_closed("F1112"))
            self.assertEqual(hold.pretooluse_decide(self.update(1, "completed"))[0], "deny")
        self.assertEqual(run.call_count, 2)

    def test_other_account_closed_subject_completes_without_a_read(self):
        """Reforge epoch 1 (C): a K/Y/D `— closed` entry leaves on the lane's word."""
        self.entry(1, "K12 — closed")
        with mock.patch.object(hold.subprocess, "run") as run:
            self.assertEqual(hold.pretooluse_decide(self.update(1, "completed"))[0], "allow")
        run.assert_not_called()
        self.entry(1, "K12 — L2D posted")
        self.assertEqual(hold.pretooluse_decide(self.update(1, "completed"))[0], "deny")

    def test_unreadable_task_file_denies(self):
        """Epoch 3 (AC1): an unreadable task file denies; it never lifts the hold."""
        self.entry(1, "H2463 — closed (abc)")
        with self.closed(True):
            self.assertEqual(hold.pretooluse_decide(self.update(1, "completed"))[0], "allow")
            (self.tasks / "2.json").write_text("{not json")
            verdict, reason = hold.pretooluse_decide(self.update(1, "completed"))
        self.assertEqual(verdict, "deny")
        self.assertIn("could not be read", reason)

    def test_an_empty_proposed_subject_is_applied(self):
        """Epoch 3 pass 1: '' removes the key, so it is a rename away."""
        self.entry(1, "H2463 — L2D posted · waiting on Lane 1 review", status="pending")
        with self.closed(False):
            self.assertEqual(hold.pretooluse_decide(self.update(1, None, subject=""))[0], "deny")

    def test_an_unexpected_error_denies(self):
        """Pass 1 (fail-direction): any exception on the PreToolUse path denies."""
        self.entry(1, "H1 — review")
        out = io.StringIO()
        with mock.patch.object(hold, "issue_closed", side_effect=ImportError("batch_auth")), \
                mock.patch.object(sys, "stdin", io.StringIO(json.dumps(
                    self.update(1, "completed")))), redirect_stdout(out):
            hold.main()
        self.assertEqual(json.loads(out.getvalue())["hookSpecificOutput"]["permissionDecision"],
                         "deny")

    def test_the_lock_is_the_task_directory_and_survives_prune(self):
        """Pass 1 (fail-direction): no lock file of ours for prune to unlink."""
        owed.record("F9", "handoff", session=SESSION)
        old = time.time() - 8 * 86400
        os.utime(owed.OWED_DIR / SESSION / "F9.json", (old, old))
        with owed.session_lock(SESSION):
            owed.prune()
            self.assertFalse((owed.OWED_DIR / SESSION / ".lock").exists())
        self.assertTrue(self.tasks.is_dir())

    def test_main_prints_json_deny(self):
        self.entry(1, "H1 — review")
        out = io.StringIO()
        with self.closed(False), mock.patch.object(sys, "stdin", io.StringIO(
                json.dumps(self.update(1, "completed")))), redirect_stdout(out):
            self.assertEqual(hold.main(), 0)
        decision = json.loads(out.getvalue())["hookSpecificOutput"]
        self.assertEqual(decision["permissionDecision"], "deny")


class Stop(Base):
    """Reforge epoch 4: a marker is cleared only by PostToolUse on a
    TaskCreate/TaskUpdate that gives an entry carrying the key its subject;
    Stop compares nothing."""

    def post(self, tool, **tool_input):
        return {"hook_event_name": "PostToolUse", "tool_name": tool, "session_id": SESSION,
                "tool_input": tool_input}

    def test_l2d_then_stop_without_entry_update_is_refused(self):
        self.entry(1, "H2463 — implementing")
        owed.record("H2463", "completion", session=SESSION)
        verdict, reason = hold.stop_decide(self.stop())
        self.assertEqual(verdict, "block")
        self.assertIn("H2463", reason)
        self.assertIn(hold.SHAPE, reason)

    def test_status_only_update_does_not_settle(self):
        # The entry is open and carries the key, so only the missing subject
        # can keep the marker (kill check at b323003: no entry was vacuous).
        owed.record("H2463", "completion", session=SESSION, now=time.time() - 5)
        self.entry(1, "H2463 — implementing")
        self.assertIsNone(hold.posttooluse_decide(self.post("TaskUpdate", taskId="1",
                                                            status="in_progress")))
        self.assertEqual(hold.stop_decide(self.stop())[0], "block")

    def test_rewritten_subject_settles_and_clears(self):
        owed.record("H2463", "completion", session=SESSION, now=time.time() - 5)
        # harmonic-forge#1715: owned elsewhere, so only the marker can block.
        self.entry(1, "H2463 — L2D posted · waiting on Lane 1 review", status="pending",
                   owner="lane2")
        self.assertEqual(hold.posttooluse_decide(self.post(
            "TaskUpdate", taskId="1", subject="H2463 — L2D posted · waiting on Lane 1 review")),
            "H2463")
        self.assertEqual(hold.stop_decide(self.stop())[0], "allow")
        self.assertEqual(owed.markers(SESSION), [])

    def test_a_created_entry_settles_a_key_that_had_none(self):
        """Pass 2 survivors 2 and 5: no history guess; creating the entry settles it."""
        owed.record("H2500", "completion", session=SESSION)
        self.assertEqual(hold.stop_decide(self.stop())[0], "block")
        self.entry(1, "H2500 — L2D posted", status="pending", mtime=time.time() + 5,
                   owner="lane2")  # harmonic-forge#1715: only the marker can block
        hold.posttooluse_decide(self.post("TaskCreate", subject="H2500 — L2D posted"))
        self.assertEqual(hold.stop_decide(self.stop())[0], "allow")

    def test_a_reopened_issue_with_only_a_completed_entry_owes_one(self):
        """Pass 2 survivor 2: a completed entry from an earlier close never settles."""
        self.entry(1, "F900 — closed (abc)", status="completed")
        owed.record("F900", "handoff", session=SESSION)
        self.assertEqual(hold.stop_decide(self.stop())[0], "block")

    def test_another_keys_subject_does_not_settle(self):
        owed.record("F9", "handoff", session=SESSION)
        hold.posttooluse_decide(self.post("TaskUpdate", taskId="1", subject="F90 — review"))
        hold.posttooluse_decide(self.post("TaskCreate", subject="memory fold F9"))
        self.assertEqual([m["key"] for m in owed.markers(SESSION)], ["F9"])

    def test_a_later_post_needs_a_later_update(self):
        self.entry(1, "F9 — handoff")
        owed.record("F9", "handoff", session=SESSION)
        hold.posttooluse_decide(self.post("TaskUpdate", taskId="1", subject="F9 — handoff"))
        owed.record("F9", "close", session=SESSION)
        self.assertEqual(hold.stop_decide(self.stop())[0], "block")

    def test_close_then_closed_subject_then_complete_stop_allows(self):
        # harmonic-forge#1715: owner operator, so only the marker can block.
        self.entry(1, "F1112 — merged 5a1b2c3 · waiting on YOU: close", status="pending",
                   owner="operator")
        owed.record("F1112", "close", session=SESSION)
        with self.closed(True):
            self.assertEqual(hold.stop_decide(self.stop())[0], "block")
            self.entry(1, "F1112 — closed (5a1b2c3)", status="pending", owner="operator")
            hold.posttooluse_decide(self.post("TaskUpdate", taskId="1",
                                              subject="F1112 — closed (5a1b2c3)"))
            self.assertEqual(hold.pretooluse_decide(self.update(1, "completed"))[0], "allow")
            self.assertEqual(hold.stop_decide(self.stop())[0], "allow")

    def test_question_turn_is_not_refused(self):
        owed.record("F9", "handoff", session=SESSION)
        self.assertEqual(hold.stop_decide(self.stop())[0], "block")  # owed without the guard
        transcript = self.tmp / "t.jsonl"
        transcript.write_text(json.dumps({"type": "assistant", "message": {"content": [
            {"type": "text", "text": "Should I post the rework now?"}]}}) + "\n")
        self.assertEqual(hold.stop_decide(self.stop(transcript_path=str(transcript)))[0], "allow")

    def _tick_verdict(self, *records):
        """harmonic-forge#1418: Stop verdict for a transcript of these records."""
        transcript = self.tmp / "t.jsonl"
        transcript.write_text("".join(json.dumps({"type": "assistant", "message": {
            "content": [r]}}) + "\n" for r in records), encoding="utf-8")
        return hold.stop_decide(self.stop(transcript_path=str(transcript)))[0]

    def test_a_dot_tick_decides_as_a_textless_tick(self):
        """harmonic-forge#1418: a `\u00b7`-only turn neither hides an earlier
        question nor differs from a textless turn."""
        owed.record("F9", "handoff", session=SESSION)
        question = {"type": "text", "text": "Should I post the rework now?"}
        wakeup = {"type": "tool_use", "id": "toolu_1", "name": "ScheduleWakeup",
                  "input": {"delaySeconds": 1200}}
        dot = {"type": "text", "text": "\u00b7"}
        self.assertEqual(self._tick_verdict(question, wakeup, dot),
                         self._tick_verdict(question, wakeup))
        self.assertEqual(self._tick_verdict(question, wakeup, dot), "allow")
        self.assertEqual(self._tick_verdict(wakeup, dot), self._tick_verdict(wakeup))
        self.assertEqual(self._tick_verdict(wakeup, dot), "block")

    def test_the_latest_marker_wins(self):
        owed.record("F9", "close", session=SESSION)
        owed.record("F9", "handoff", session=SESSION)
        marker = json.loads((owed.OWED_DIR / SESSION / "F9.json").read_text())
        self.assertEqual(marker["kind"], "handoff")
        self.assertNotIn("subject", marker)

    def test_marker_write_is_atomic(self):
        owed.record("F9", "handoff", session=SESSION)
        before = (owed.OWED_DIR / SESSION / "F9.json").read_text()
        with mock.patch.object(owed.os, "replace", side_effect=OSError("killed")):
            self.assertFalse(owed.record("F9", "close", session=SESSION))
        self.assertEqual((owed.OWED_DIR / SESSION / "F9.json").read_text(), before)

    def test_stop_hook_active_allows(self):
        owed.record("F9", "handoff", session=SESSION)
        self.assertEqual(hold.stop_decide(self.stop())[0], "block")  # owed without the guard
        out = io.StringIO()
        payload = self.stop(stop_hook_active=True)
        with mock.patch.object(sys, "stdin", io.StringIO(json.dumps(payload))), \
                redirect_stdout(out):
            hold.main()
        self.assertEqual(out.getvalue(), "")

    def test_removing_an_entry_never_settles_its_key(self):
        """Pass 1 (correctness, fail-direction, second-run): a rename that
        completes or deletes in the same call leaves no rewritten entry."""
        # The marker predates the entry writes, so only the status check can
        # keep it (kill check at 9a8eb1f).
        owed.record("H5", "completion", session=SESSION, now=time.time() - 5)
        self.entry(1, "H5 — implementing")
        self.entry(2, "H5 — rebase")
        self.entry(3, "run lint")
        for task_id, status in (("1", "completed"), ("3", "deleted")):
            hold.posttooluse_decide(self.post("TaskUpdate", taskId=task_id, status=status,
                                              subject="H5 — L2D posted"))
        self.assertEqual([m["key"] for m in owed.markers(SESSION)], ["H5"])

    def test_renaming_a_left_entry_never_settles_its_key(self):
        """Pass 1 (second-run): the renamed entry must still be open."""
        owed.record("H5", "completion", session=SESSION, now=time.time() - 5)
        self.entry(1, "H5 — L2D posted", status="completed")
        hold.posttooluse_decide(self.post("TaskUpdate", taskId="1", subject="H5 — L2D posted"))
        self.assertEqual([m["key"] for m in owed.markers(SESSION)], ["H5"])

    def test_a_post_recorded_after_the_entry_write_keeps_its_marker(self):
        """Pass 2 (codex, sticky PATCH): a late clear never erases a newer post."""
        now = time.time()
        self.entry(1, "H5 — L2D posted", mtime=now - 10)
        owed.record("H5", "rework", session=SESSION, now=now)
        hold.posttooluse_decide(self.post("TaskUpdate", taskId="1", subject="H5 — L2D posted"))
        self.assertEqual([m["key"] for m in owed.markers(SESSION)], ["H5"])

    def test_main_routes_posttooluse_to_the_clear(self):
        owed.record("F9", "handoff", session=SESSION, now=time.time() - 5)
        self.entry(1, "F9 — handoff posted")
        payload = self.post("TaskUpdate", taskId="1", subject="F9 — handoff posted")
        with mock.patch.object(sys, "stdin", io.StringIO(json.dumps(payload))), \
                redirect_stdout(io.StringIO()):
            hold.main()
        self.assertEqual(owed.markers(SESSION), [])

    def test_no_lane_session_is_exempt(self):
        self.entry(1, "H1 — review")
        owed.record("F9", "handoff", session=SESSION)
        self.assertEqual(hold.stop_decide(self.stop())[0], "block")  # owed without the guard
        with mock.patch.dict(os.environ, {}, clear=True), self.closed(False):
            self.assertEqual(hold.stop_decide(self.stop())[0], "allow")
            self.assertEqual(hold.pretooluse_decide(self.update(1, "completed"))[0], "allow")
            self.assertIsNone(hold.posttooluse_decide(self.post("TaskCreate", subject="F9 — x")))


class Store(Base):
    def test_record_without_session_writes_nothing(self):
        self.assertFalse(owed.record("F9", "handoff", session=""))
        self.assertFalse((self.tmp / "owed").exists())

    def test_record_post_resolves_key_and_never_raises(self):
        with mock.patch.dict(os.environ, {"CLAUDE_CODE_SESSION_ID": SESSION}):
            owed.record_post("vitalharmony/harmonic-forge", 1126, "handoff")
            with mock.patch.object(owed, "record", side_effect=RuntimeError("boom")):
                owed.record_post("vitalharmony/harmonic-forge", 1126, "handoff")
        self.assertEqual([m["key"] for m in owed.markers(SESSION)], ["F1126"])

    def test_prune_drops_old_markers(self):
        owed.record("F9", "handoff", session=SESSION)
        old = time.time() - 8 * 86400
        os.utime(owed.OWED_DIR / SESSION / "F9.json", (old, old))
        owed.prune()
        self.assertEqual(owed.markers(SESSION), [])
        self.assertFalse((owed.OWED_DIR / SESSION).exists())

    def test_prune_never_drops_a_pending_removal(self):
        """Pass 2 (codex, sticky PATCH): an old pending record still protects."""
        owed.mark_pending(SESSION, "1")
        old = time.time() - 30 * 86400
        os.utime(owed.OWED_DIR / SESSION / ".pending" / "1", (old, old))
        owed.prune()
        self.assertEqual(owed.pending_removals(SESSION), {"1"})

    def test_prune_keeps_a_fresh_marker_in_an_old_directory(self):
        """Preclose epoch 1 pass 2: an overwrite leaves the directory's mtime old."""
        owed.record("F9", "handoff", session=SESSION)
        old = time.time() - 8 * 86400
        os.utime(owed.OWED_DIR / SESSION, (old, old))
        owed.prune()
        self.assertEqual([m["key"] for m in owed.markers(SESSION)], ["F9"])


def _calls_record_post(path: Path) -> bool:
    tree = ast.parse(path.read_text())
    return any(isinstance(node, ast.Call) and isinstance(node.func, ast.Attribute)
               and node.func.attr == "record_post" for node in ast.walk(tree))


class InProgressAtStop(Base):
    """harmonic-forge#1445: Stop refuses a turn end while an entry is in_progress."""

    def test_an_in_progress_entry_blocks_and_is_named(self):
        self.entry(1, "F1291 — PATCH committed · waiting on nothing implement", status="in_progress")
        verdict, reason = hold.stop_decide(self.stop())
        self.assertEqual(verdict, "block")
        self.assertIn("F1291 — PATCH committed", reason)

    def test_in_progress_blocks_whatever_the_subject_says(self):
        self.entry(1, "F1443 — pushed · waiting on PR CI", status="in_progress")
        self.assertEqual(hold.stop_decide(self.stop())[0], "block")

    def test_pending_entries_owned_elsewhere_never_block_whatever_their_subject(self):
        # harmonic-forge#1715: a pending entry this lane owns now blocks
        # (OwedAtStop); one owned elsewhere still never does, whatever it says.
        for i, (subject, owner) in enumerate((
                ("F1140 — deferred · waiting on nothing: 3.0 ships", "operator"),
                ("F1177 — queued · waiting on nothing: Lane 1 implements (after queue)", "ci"),
                ("H2463 — L2D posted · waiting on nobody", "lane2"))):
            self.entry(i, subject, status="pending", owner=owner)
        self.entry(9, "F1 — closed", status="completed")
        self.assertEqual(hold.stop_decide(self.stop())[0], "allow")

    def test_a_question_allows(self):
        self.entry(1, "F1291 — x · waiting on nothing", status="in_progress")
        with mock.patch.object(hold, "last_assistant_text", return_value="Should I merge it?"), \
                mock.patch.object(hold, "asks_a_question", return_value=True):
            self.assertEqual(hold.stop_decide(self.stop(transcript_path="/x"))[0], "allow")

    def test_no_lane_is_never_blocked(self):
        self.entry(1, "F1291 — x", status="in_progress")
        with mock.patch.dict(os.environ, {"LANE": ""}):
            self.assertEqual(hold.stop_decide(self.stop())[0], "allow")

    def test_a_missing_task_directory_allows_silently(self):
        shutil.rmtree(self.tasks)
        err = io.StringIO()
        with mock.patch("sys.stderr", err):
            self.assertEqual(hold.stop_decide(self.stop())[0], "allow")
        self.assertEqual(err.getvalue(), "")
        self.assertEqual(owed.read_entries(SESSION), [])

    def test_a_missing_task_directory_allows_a_task_update(self):
        shutil.rmtree(self.tasks)
        self.assertEqual(hold.pretooluse_decide(self.update(1, "completed"))[0], "allow")

    def test_an_unreadable_task_file_allows_with_a_note(self):
        (self.tasks / "1.json").write_text("{not json")
        err = io.StringIO()
        with mock.patch("sys.stderr", err):
            self.assertEqual(hold.stop_decide(self.stop())[0], "allow")
        self.assertIn("rule 4 not checked", err.getvalue())

    def test_a_marker_and_an_in_progress_entry_are_named_in_one_block(self):
        """Pass 1 cluster: the chain's one block must name both reasons."""
        owed.record("F9", "handoff", session=SESSION)
        self.entry(1, "F1291 — PATCH committed · implement", status="in_progress")
        verdict, reason = hold.stop_decide(self.stop())
        self.assertEqual(verdict, "block")
        self.assertIn("F9", reason)
        self.assertIn("F1291 — PATCH committed", reason)

    def test_stop_hook_active_still_allows(self):
        self.entry(1, "F1291 — x", status="in_progress")
        out = io.StringIO()
        payload = self.stop(stop_hook_active=True)
        with mock.patch.object(sys, "stdin", io.StringIO(json.dumps(payload))), redirect_stdout(out):
            hold.main()
        self.assertEqual(out.getvalue(), "")


class OwedAtStop(Base):
    """harmonic-forge#1715 (R-0436): Stop refuses a turn end while an open
    entry is this lane's own ready work, by `tick_scan.classify`."""

    def raw_entry(self, task_id, subject, metadata, status="pending"):
        (self.tasks / f"{task_id}.json").write_text(json.dumps(
            {"id": str(task_id), "subject": subject, "status": status,
             "blocks": [], "blockedBy": [], "metadata": metadata}))

    def test_an_owed_pending_entry_blocks_and_is_named(self):
        """AC1/AC2."""
        self.entry(1, "F1688 — handoff read · waiting on nothing implement", status="pending")
        verdict, reason = hold.stop_decide(self.stop())
        self.assertEqual(verdict, "block")
        self.assertIn("F1688 — handoff read · waiting on nothing implement", reason)
        self.assertIn("R-0436", reason)
        self.assertIn("owed-own-queue", reason)
        self.assertIn("Start the next one now", reason)
        for owner in ("`operator`", "`lane2`", "`lane3`", "`ci`", "`bg` with its `bg_ref`"):
            self.assertIn(owner, reason)
        self.assertIn("`waiting on` in its subject", reason)
        # Pending-only: no in_progress section, so no line pointing at one.
        self.assertNotIn("each in_progress entry above", reason)

    def test_a_lane_owned_entry_reading_waiting_on_still_blocks(self):
        """AC1: the owner decides, never the subject's `waiting on` text."""
        self.entry(1, "F1: waiting on nothing", status="pending")
        self.assertEqual(hold.stop_decide(self.stop())[0], "block")

    def test_an_operator_owned_entry_naming_this_lane_allows(self):
        """AC1/AC5 kill check: the subject names lane1 and Lane 1, the owner
        field says operator, and only the field is read."""
        self.entry(1, "F5 — FORCE owed · lane1 Lane 1 implements after the line", status="pending",
                   owner="operator")
        self.assertEqual(hold.stop_decide(self.stop())[0], "allow")

    def test_entries_owned_elsewhere_allow(self):
        """AC5: operator, lane2, and bg with its bg_ref."""
        for i, metadata in enumerate(({"owner": "operator"}, {"owner": "lane2"},
                                      {"owner": "bg", "bg_ref": "b7x2 check-full"})):
            with self.subTest(metadata=metadata):
                self.raw_entry(i, f"F{100 + i} — waiting on someone", metadata)
                self.assertEqual(hold.stop_decide(self.stop())[0], "allow")

    def test_the_lane_comes_from_LANE(self):
        self.entry(1, "F7 — review", status="pending")  # owner lane1
        with mock.patch.dict(os.environ, {"LANE": "2"}):
            self.assertEqual(hold.stop_decide(self.stop())[0], "allow")
            self.entry(2, "F8 — implement", status="pending", owner="lane2")
            self.assertEqual(hold.stop_decide(self.stop())[0], "block")

    def test_a_completed_entry_this_lane_owns_allows(self):
        self.entry(1, "F9 — closed (abc)", status="completed")
        self.assertEqual(hold.stop_decide(self.stop())[0], "allow")

    def test_a_question_ending_turn_allows_with_owed_entries(self):
        """AC3."""
        self.entry(1, "F1688 — implement", status="pending")
        self.assertEqual(hold.stop_decide(self.stop())[0], "block")  # owed without the guard
        transcript = self.tmp / "t.jsonl"
        transcript.write_text(json.dumps({"type": "assistant", "message": {"content": [
            {"type": "text", "text": "Should I implement F1688 next?"}]}}) + "\n")
        self.assertEqual(hold.stop_decide(self.stop(transcript_path=str(transcript)))[0], "allow")

    def test_an_unreadable_list_allows_with_a_note(self):
        """AC3: read_entries raising OSError never blocks."""
        self.entry(1, "F1688 — implement", status="pending")
        err = io.StringIO()
        with mock.patch.object(owed, "read_entries", side_effect=OSError("boom")), \
                mock.patch("sys.stderr", err):
            self.assertEqual(hold.stop_decide(self.stop())[0], "allow")
        self.assertIn("task list unreadable at Stop", err.getvalue())

    def test_a_shared_list_skips_the_owed_section(self):
        """Handoff step 2a: the tick refuses a shared or team list, so Stop does too."""
        self.entry(1, "F1688 — implement", status="pending")
        err = io.StringIO()
        with mock.patch.dict(os.environ, {owed.SHARED_LIST_ENV: "team-x"}), \
                mock.patch("sys.stderr", err):
            self.assertEqual(hold.stop_decide(self.stop())[0], "allow")
        self.assertIn("owed entries not checked", err.getvalue())

    def test_no_lane_or_no_session_allows(self):
        """AC3."""
        self.entry(1, "F1688 — implement", status="pending")
        with mock.patch.dict(os.environ, {"LANE": ""}):
            self.assertEqual(hold.stop_decide(self.stop())[0], "allow")
        self.assertEqual(hold.stop_decide({"hook_event_name": "Stop"})[0], "allow")

    def test_stop_hook_active_allows(self):
        """AC3: one block per stop chain."""
        self.entry(1, "F1688 — implement", status="pending")
        self.assertEqual(hold.stop_decide(self.stop())[0], "block")  # owed without the guard
        out = io.StringIO()
        payload = self.stop(stop_hook_active=True)
        with mock.patch.object(sys, "stdin", io.StringIO(json.dumps(payload))), redirect_stdout(out):
            hold.main()
        self.assertEqual(out.getvalue(), "")

    def test_an_owed_in_progress_entry_is_named_once_under_in_progress(self):
        """Pass-1 cluster PATCH (mechanism B): named once, under in_progress, and
        still given the R-0436 owner guidance AC2 requires of every owed entry."""
        self.entry(1, "F1291 — PATCH committed", status="in_progress")
        verdict, reason = hold.stop_decide(self.stop())
        self.assertEqual(verdict, "block")
        self.assertEqual(reason.count("F1291 — PATCH committed"), 1)
        self.assertIn("still in_progress", reason)
        self.assertIn("R-0436", reason)
        self.assertIn("`operator`", reason)
        self.assertIn("each in_progress entry above that this lane owns", reason)
        self.assertLess(reason.index("still in_progress"), reason.index("R-0436"))

    def test_an_owed_section_fault_keeps_the_other_blocks(self):
        """Pass-1 cluster PATCH (mechanism A): a fault in the owed section (a
        tick_scan that cannot import) drops only that section; the in_progress
        block origin/main shows still fires."""
        self.entry(1, "F1291 — PATCH committed", status="in_progress")
        err = io.StringIO()
        with mock.patch.object(hold, "_owed_entries", side_effect=SyntaxError("mid-edit")), \
                mock.patch("sys.stderr", err):
            verdict, reason = hold.stop_decide(self.stop())
        self.assertEqual(verdict, "block")
        self.assertIn("still in_progress", reason)
        self.assertIn("owed entries not checked at Stop", err.getvalue())

    def test_all_three_reasons_are_named_in_one_block(self):
        """AC4 (harmonic-forge#1445 pass-1 rule)."""
        owed.record("F9", "handoff", session=SESSION)
        self.entry(1, "F1291 — PATCH committed", status="in_progress")
        self.entry(2, "F1688 — implement", status="pending")
        verdict, reason = hold.stop_decide(self.stop())
        self.assertEqual(verdict, "block")
        sections = reason.split("\n\n")
        self.assertTrue(sections[0].startswith("Task-list entries owe an update"))
        self.assertIn("F9", reason)
        self.assertIn("F1291 — PATCH committed", reason)
        self.assertIn("F1688 — implement", reason)
        self.assertLess(reason.index("still in_progress"), reason.index("R-0436"))

    def test_main_prints_one_block_naming_the_owed_entry(self):
        self.entry(1, "F1688 — implement", status="pending")
        out = io.StringIO()
        with mock.patch.object(sys, "stdin", io.StringIO(json.dumps(self.stop()))), \
                redirect_stdout(out):
            hold.main()
        decision = json.loads(out.getvalue())
        self.assertEqual(decision["decision"], "block")
        self.assertIn("F1688 — implement", decision["reason"])


class Wiring(unittest.TestCase):
    def test_l2_post_records_marker(self):
        self.assertTrue(_calls_record_post(ROOT / "tools" / "gh" / "l2_post.py"))

    def test_l1_post_and_post_comment_record_markers(self):
        for name in ("l1_post.py", "post_comment.py"):
            self.assertTrue(_calls_record_post(ROOT / "tools" / "gh" / name), name)

    def test_settings_wire_tasklist_hooks(self):
        # harmonic-forge#1307: both scripts are lane-only (class A), so their
        # wiring is pinned in the Forge lane hook set every lane launch passes,
        # not in a project settings file a later change removes them from.
        hooks = json.loads((ROOT / "tools" / "lane" / "lane_hooks.json").read_text())["hooks"]

        def wired(event, matcher, script):
            return any((matcher is None or e.get("matcher") == matcher)
                       and any(script in h["command"] for h in e["hooks"])
                       for e in hooks.get(event, []))
        self.assertTrue(wired("PreToolUse", "TaskUpdate", "tasklist_hold.py"))
        self.assertTrue(wired("Stop", None, "tasklist_hold.py"))
        self.assertTrue(wired("PostToolUse", "Bash", "record_tasklist_post.py"))
        # Epoch 4: the marker clear, and the recorder on a failed Bash call
        # (AC0 probe: a nonzero Bash call routes to PostToolUseFailure).
        self.assertTrue(wired("PostToolUse", "TaskCreate|TaskUpdate", "tasklist_hold.py"))
        self.assertTrue(wired("PostToolUseFailure", "Bash", "record_tasklist_post.py"))
        self.assertTrue(wired("PostToolUseFailure", "TaskUpdate", "tasklist_hold.py"))

    def test_recorder_timeout_exceeds_its_network_budget(self):
        """Preclose epoch 1 pass 2: a hook killed at its timeout writes no marker."""
        import record_tasklist_post
        hooks = json.loads((ROOT / "tools" / "lane" / "lane_hooks.json").read_text())["hooks"]
        timeouts = [h.get("timeout", 60)
                    for event in ("PostToolUse", "PostToolUseFailure")
                    for e in hooks.get(event, []) for h in e["hooks"] if "record_tasklist_post.py" in h["command"]]
        self.assertTrue(timeouts)
        self.assertTrue(all(t > record_tasklist_post.NETWORK_BUDGET for t in timeouts), timeouts)

    def test_entry_shape_lives_only_in_hook(self):
        files = [ROOT / "3-lane-protocol.md", *sorted((ROOT / "rules").glob("*.md"))]
        hits = [f"{f.name}:{n}" for f in files
                for n, line in enumerate(f.read_text().splitlines(), 1) if "· waiting on" in line]
        self.assertEqual(hits, [])
        self.assertIn(hold.SHAPE, hold.__doc__)
        r0413 = re.search(r"<!-- R-0413 -->\n(.*?)\n<!-- /R-0413 -->",
                          (ROOT / "3-lane-protocol.md").read_text(), re.S).group(1)
        self.assertIn("tools/hooks/tasklist_hold.py", r0413)


class OtherLanePostTests(Base):
    """harmonic-forge#1221: another lane's post on a held issue owes the entry
    an update, recorded by the belt's comment watch."""

    POSTED = "2026-10-28T12:00:00Z"

    def _posted(self):
        return owed._epoch(self.POSTED)

    def stale(self, **kw):
        return owed.record_if_stale("vitalharmony/hrse", 2384, "l1 — ready-for-l3",
                                    kw.pop("created_at", self.POSTED), session=SESSION, **kw)

    def test_an_entry_older_than_the_post_is_marked(self):
        """AC1."""
        self.entry(1, "H2384 — L2D ca2ca1733 · waiting on Lane 1 review", "pending",
                   mtime=self._posted() - 60)
        self.assertTrue(self.stale())
        self.assertEqual([m["key"] for m in owed.markers(SESSION)], ["H2384"])
        verdict, _reason = hold.stop_decide({"session_id": SESSION})
        self.assertEqual(verdict, "block")

    def test_an_entry_written_after_the_post_is_not_marked(self):
        """AC2."""
        self.entry(1, "H2384 — ready-for-l3 posted · waiting on Lane 3 spec", "pending",
                   mtime=self._posted() + 60)
        self.assertFalse(self.stale())
        self.assertEqual(owed.markers(SESSION), [])

    def test_no_open_entry_records_nothing(self):
        self.entry(1, "H2384 — closed", "completed", mtime=self._posted() - 60)
        self.assertFalse(self.stale())
        self.assertEqual(owed.markers(SESSION), [])

    def test_another_accounts_key_records_nothing(self):
        """AC4, and harmonic-forge#2033 for `P`."""
        for key in ("K65", "P65"):
            self.entry(1, f"{key} — handoff posted · waiting on Lane 2", "pending",
                       mtime=self._posted() - 60)
            with self.subTest(key=key), mock.patch.object(owed, "key_for", return_value=key):
                self.assertFalse(self.stale())
                self.assertEqual(owed.markers(SESSION), [])

    def test_an_unreadable_task_list_never_raises(self):
        """AC6."""
        with mock.patch.object(owed, "read_entries", side_effect=OSError("denied")):
            self.assertFalse(self.stale())
        self.assertEqual(owed.markers(SESSION), [])

    def test_an_unparseable_created_at_never_raises(self):
        """AC6."""
        self.entry(1, "H2384 — L2D · waiting on Lane 1 review", "pending",
                   mtime=self._posted() - 60)
        self.assertFalse(self.stale(created_at="not-a-date"))
        self.assertEqual(owed.markers(SESSION), [])

    def test_a_resolver_that_cannot_load_is_named_on_stderr(self):
        """AC6 (pass-1 survivor 2): a batch_auth import failure is logged, not
        mistaken for an unknown repo."""
        err = io.StringIO()
        with mock.patch.dict(sys.modules, {"batch_auth": None}), \
                mock.patch("sys.stderr", err):
            self.assertIsNone(owed.key_for("vitalharmony/hrse", 2384))
        self.assertIn("key resolver unavailable", err.getvalue())

    def test_an_unknown_repo_stays_silent(self):
        err = io.StringIO()
        with mock.patch("sys.stderr", err):
            self.assertIsNone(owed.key_for("nobody/nothing", 1))
        self.assertEqual(err.getvalue(), "")

    def test_a_raising_resolver_is_named_on_stderr(self):
        """AC6 (pass-2 survivor 2)."""
        import batch_auth
        err = io.StringIO()
        with mock.patch.object(batch_auth, "issue_key", side_effect=RuntimeError("boom")), \
                mock.patch("sys.stderr", err):
            self.assertIsNone(owed.key_for("vitalharmony/hrse", 2384))
        self.assertIn("key resolve failed", err.getvalue())


class Park(Base):
    """harmonic-forge#1281 AC3-AC7: the operator's `PARK <KEY>` grant lets
    this session remove an open issue's last entry once."""

    KEY = "H2621"
    SUBJECT = "H2621 — parked in milestone 3.2 · waiting on nothing"
    DENIED = "is still open, and this is its only entry"

    def setUp(self):
        super().setUp()
        import park_grant
        self.park_grant = park_grant
        self.park_dir = self.tmp / "park"
        patcher = mock.patch.object(park_grant, "PARK_STATE_DIR", self.park_dir)
        patcher.start()
        self.addCleanup(patcher.stop)

    def grant(self, session=SESSION, key=KEY, now=None):
        from datetime import datetime, timezone
        return self.park_grant.write(key, session, f"PARK {key}",
                                     now or datetime.now(timezone.utc))

    def stored(self, session=SESSION, key=KEY):
        return json.loads((self.park_dir / session / f"{key}.json").read_text())

    def decide(self, status, task_id=1):
        with self.closed(False):
            return hold.pretooluse_decide(self.update(task_id, status))

    def test_parked_last_entry_of_open_issue_completes(self):
        self.entry(1, self.SUBJECT)
        self.grant()
        self.assertEqual(self.decide("completed"), ("allow", ""))
        self.assertIsNotNone(self.stored()["consumed_at"])

    def test_parked_last_entry_of_open_issue_deletes(self):
        self.entry(1, self.SUBJECT)
        self.grant()
        self.assertEqual(self.decide("deleted"), ("allow", ""))
        self.assertIsNotNone(self.stored()["consumed_at"])

    def test_park_grant_is_single_use(self):
        self.entry(1, self.SUBJECT)
        self.grant()
        self.assertEqual(self.decide("completed")[0], "allow")
        (self.tasks / "1.json").unlink()
        self.entry(2, self.SUBJECT)
        verdict, reason = self.decide("completed", task_id=2)
        self.assertEqual(verdict, "deny")
        self.assertIn(self.DENIED, reason)

    def test_consume_failure_denies_and_leaves_grant_unspent(self):
        # A usable grant whose consume raises (a full disk, a read-only store, or a
        # parallel TaskUpdate that consumed it first) must deny, never allow unspent.
        self.entry(1, self.SUBJECT)
        self.grant()
        with mock.patch.object(self.park_grant, "consume", side_effect=OSError("disk full")):
            verdict, reason = self.decide("completed")
        self.assertEqual(verdict, "deny")
        self.assertIn("PARK grant could not be consumed", reason)
        self.assertIsNone(self.stored()["consumed_at"])

    def test_other_sessions_grant_does_not_unlock(self):
        self.entry(1, self.SUBJECT)
        self.grant(session="sess-other")
        verdict, reason = self.decide("completed")
        self.assertEqual(verdict, "deny")
        self.assertIn(self.DENIED, reason)
        # A grant file at this session's path that records another session.
        grant = self.grant()
        grant["session"] = "sess-other"
        (self.park_dir / SESSION / f"{self.KEY}.json").write_text(json.dumps(grant))
        verdict, reason = self.decide("completed")
        self.assertEqual(verdict, "deny")
        self.assertIn(self.DENIED, reason)

    def test_expired_grant_does_not_unlock(self):
        from datetime import datetime, timedelta, timezone
        self.entry(1, self.SUBJECT)
        self.grant(now=datetime.now(timezone.utc) - timedelta(hours=1, minutes=1))
        verdict, reason = self.decide("completed")
        self.assertEqual(verdict, "deny")
        self.assertIn(self.DENIED, reason)
        self.assertIsNone(self.stored()["consumed_at"])

    def test_grant_for_other_key_does_not_unlock(self):
        self.entry(1, self.SUBJECT)
        self.grant(key="H2622")
        verdict, reason = self.decide("completed")
        self.assertEqual(verdict, "deny")
        self.assertIn(self.DENIED, reason)
        self.assertIsNone(self.stored(key="H2622")["consumed_at"])
        # A grant file at this key's path that records another key.
        grant = self.grant()
        grant["key"] = "H2622"
        (self.park_dir / SESSION / f"{self.KEY}.json").write_text(json.dumps(grant))
        self.assertEqual(self.decide("completed")[0], "deny")

    def test_consumed_grant_does_not_unlock(self):
        self.entry(1, self.SUBJECT)
        self.grant()
        self.park_grant.consume(SESSION, self.KEY)
        verdict, reason = self.decide("completed")
        self.assertEqual(verdict, "deny")
        self.assertIn(self.DENIED, reason)

    def test_owed_marker_denies_and_keeps_grant(self):
        self.entry(1, self.SUBJECT)
        self.grant()
        owed.record(self.KEY, "handoff", session=SESSION)
        verdict, reason = self.decide("completed")
        self.assertEqual(verdict, "deny")
        self.assertIn("owes an entry update", reason)
        self.assertIn("PARK grant is kept", reason)
        self.assertIsNone(self.stored()["consumed_at"])
        self.assertTrue(self.park_grant.usable(SESSION, self.KEY))

    def test_rename_away_is_not_a_park_and_keeps_grant(self):
        self.entry(1, self.SUBJECT)
        self.grant()
        with self.closed(False):
            verdict, reason = hold.pretooluse_decide(
                self.update(1, "in_progress", subject="H9 — other"))
        self.assertEqual(verdict, "deny")
        self.assertIn(self.DENIED, reason)
        self.assertIsNone(self.stored()["consumed_at"])

    def test_parked_removal_makes_no_state_read(self):
        """harmonic-forge#2301: only the milestone is read, and a failed read of it
        still leaves the grant usable."""
        self.entry(1, self.SUBJECT)
        self.grant()
        self.future.side_effect = RuntimeError("gh timed out")
        with mock.patch.object(subprocess, "run", side_effect=AssertionError("gh called")):
            self.assertEqual(hold.pretooluse_decide(self.update(1, "completed")), ("allow", ""))
        self.assertIsNotNone(self.stored()["consumed_at"])

    def test_parked_other_account_key_completes(self):
        self.entry(1, "K12 — parked · waiting on nothing")
        self.grant(key="K12")
        self.assertEqual(self.decide("completed"), ("allow", ""))

    def test_post_after_park_requires_new_entry(self):
        self.entry(1, self.SUBJECT)
        self.grant()
        self.assertEqual(self.decide("completed")[0], "allow")
        (self.tasks / "1.json").unlink()
        owed.record(self.KEY, "handoff", session=SESSION)
        verdict, reason = hold.stop_decide(self.stop())
        self.assertEqual(verdict, "block")
        self.assertIn(self.KEY, reason)

    def test_failed_update_after_park_has_spent_the_grant(self):
        """Stated residual: consume runs in PreToolUse, so a TaskUpdate that
        then fails leaves the entry and a spent grant; PARK is typed again."""
        self.entry(1, self.SUBJECT)
        self.grant()
        self.assertEqual(self.decide("completed")[0], "allow")
        payload = {"hook_event_name": "PostToolUseFailure", "tool_name": "TaskUpdate",
                   "session_id": SESSION, "tool_input": {"taskId": "1", "status": "completed"}}
        with mock.patch.object(sys, "stdin", io.StringIO(json.dumps(payload))):
            hold.main()
        self.assertIsNotNone(self.stored()["consumed_at"])
        self.assertEqual(self.decide("completed")[0], "deny")
        self.grant()
        self.assertEqual(self.decide("completed")[0], "allow")



class OwnerField(Base):
    """harmonic-forge#1477: an open issue entry names its owner as metadata."""

    def put(self, task_id, subject, metadata=None, status="pending"):
        data = {"id": str(task_id), "subject": subject, "status": status, "blocks": [], "blockedBy": []}
        if metadata is not None:
            data["metadata"] = metadata
        (self.tasks / f"{task_id}.json").write_text(json.dumps(data))

    @staticmethod
    def create(subject, metadata=None):
        tool_input = {"subject": subject, "description": "d"}
        if metadata is not None:
            tool_input["metadata"] = metadata
        return {"hook_event_name": "PreToolUse", "tool_name": "TaskCreate",
                "session_id": SESSION, "tool_input": tool_input}

    @staticmethod
    def update(task_id, **tool_input):
        tool_input["taskId"] = str(task_id)
        return {"hook_event_name": "PreToolUse", "tool_name": "TaskUpdate",
                "session_id": SESSION, "tool_input": tool_input}

    def test_a_task_create_without_an_owner_is_denied(self):
        verdict, reason = hold.pretooluse_decide(self.create("F7 — filed · waiting on Lane 1 handoff"))
        self.assertEqual(verdict, "deny")
        self.assertIn("metadata.owner", reason)

    def test_a_task_create_with_a_valid_owner_is_allowed(self):
        for owner in hold.OWNERS:
            meta = {"owner": owner, "bg_ref": "b1"} if owner == "bg" else {"owner": owner}
            with self.subTest(owner=owner):
                self.assertEqual(hold.pretooluse_decide(self.create("F7 — x", meta))[0], "allow")

    def test_bg_needs_a_bg_ref_and_an_unknown_owner_is_denied(self):
        self.assertEqual(hold.pretooluse_decide(self.create("F7 — x", {"owner": "bg"}))[0], "deny")
        self.assertEqual(hold.pretooluse_decide(self.create("F7 — x", {"owner": "Lane 1"}))[0], "deny")

    def test_an_entry_with_no_issue_key_is_not_checked(self):
        self.assertEqual(hold.pretooluse_decide(self.create("PROBE scratch"))[0], "allow")

    def test_an_update_that_sends_no_metadata_keeps_the_stored_owner(self):
        self.put(3, "F3 — x · waiting on Lane 1 review", {"owner": "lane1"})
        self.assertEqual(hold.pretooluse_decide(self.update(3, subject="F3 — y · waiting on Lane 1 push"))[0],
                         "allow")

    def test_an_update_that_nulls_the_owner_is_denied(self):
        self.put(3, "F3 — x", {"owner": "lane1"})
        self.assertEqual(hold.pretooluse_decide(self.update(3, metadata={"owner": None}))[0], "deny")

    def test_an_ownerless_open_entry_must_gain_an_owner_on_update(self):
        self.put(4, "F4 — x", None)
        self.assertEqual(hold.pretooluse_decide(self.update(4, subject="F4 — y"))[0], "deny")
        self.assertEqual(hold.pretooluse_decide(self.update(4, subject="F4 — y",
                                                            metadata={"owner": "operator"}))[0], "allow")

    def test_completing_an_ownerless_entry_is_allowed(self):
        """Reforge pass 1 (test-honesty): the sent status must reach the owner
        check, or completing a legacy ownerless entry is denied."""
        self.put(6, "F6 — x", None)
        self.assertEqual(hold._owner_decide(hold._applied(
            json.loads((self.tasks / "6.json").read_text()), {"status": "completed"}))[0], "allow")

    def test_bg_ref_must_be_a_string(self):
        self.assertEqual(hold.pretooluse_decide(self.create("F7 — x", {"owner": "bg", "bg_ref": {"x": "y"}}))[0],
                         "deny")

    def test_lane_hooks_run_the_hold_hook_on_task_create(self):
        """Reforge pass 1 (test-honesty): the wiring itself, not a count."""
        hooks = json.loads((ROOT / "tools" / "lane" / "lane_hooks.json").read_text())["hooks"]["PreToolUse"]
        create = [h for entry in hooks if entry.get("matcher") == "TaskCreate" for h in entry["hooks"]]
        self.assertTrue(any("tasklist_hold.py" in h["command"] for h in create))
        update = [h for entry in hooks if entry.get("matcher") == "TaskUpdate" for h in entry["hooks"]]
        self.assertTrue(any("tasklist_hold.py" in h["command"] for h in update))

    def test_nulling_the_owner_is_denied_in_the_supported_store(self):
        """Pass-2 regression, supported configuration."""
        self.put(9, "F9 — x", {"owner": "lane1"})
        with mock.patch.dict(os.environ, {"CLAUDE_CODE_TASK_LIST_ID": ""}):
            self.assertEqual(hold.pretooluse_decide(self.update(9, metadata={"owner": None}))[0], "deny")

    def test_a_shared_task_list_is_allowed_as_the_stated_limit(self):
        with mock.patch.dict(os.environ, {"CLAUDE_CODE_TASK_LIST_ID": "shared"}):
            self.assertEqual(hold.pretooluse_decide(self.create("F7 — x"))[0], "allow")

    def test_a_legacy_entry_can_be_closed_and_owned_in_one_call(self):
        """Pitch inspection named case: an existing open entry with no owner is
        renamed to `<KEY> — closed` and given an owner in a single update."""
        self.put(5, "F5 — merged · waiting on YOU: close", None)
        verdict, _reason = hold.pretooluse_decide(self.update(5, subject="F5 — closed",
                                                              metadata={"owner": "lane1"}))
        self.assertEqual(verdict, "allow")


class FutureRefusal(Base):
    """harmonic-forge#2000, #2301 (R-0404): no task entry for a future issue."""

    OWNER = {"owner": "lane1"}

    @staticmethod
    def create(subject, status=None, metadata=None):
        tool_input = {"subject": subject, "description": "d",
                      "metadata": metadata if metadata is not None else {"owner": "lane1"}}
        if status is not None:
            tool_input["status"] = status
        return {"hook_event_name": "PreToolUse", "tool_name": "TaskCreate",
                "session_id": SESSION, "tool_input": tool_input}

    @staticmethod
    def edit(task_id, **tool_input):
        tool_input["taskId"] = str(task_id)
        return {"hook_event_name": "PreToolUse", "tool_name": "TaskUpdate",
                "session_id": SESSION, "tool_input": tool_input}

    def future_keys(self, *keys):
        self.future.side_effect = lambda key, *_: ("3.5", "3.3") if key in keys else None

    def test_a_task_create_naming_a_future_key_is_denied_and_its_marker_cleared(self):
        self.future_keys("F1999")
        self.assertTrue(owed.record("F1999", "discussion", session=SESSION))
        self.assertTrue(any(m.get("key") == "F1999" for m in owed.markers(SESSION)))
        verdict, reason = hold.pretooluse_decide(self.create("F1999 — filed · waiting on operator"))
        self.assertEqual(verdict, "deny")
        self.assertIn("R-0404", reason)
        self.assertFalse(any(m.get("key") == "F1999" for m in owed.markers(SESSION)))

    def test_a_refusal_keeps_the_marker_an_existing_open_entry_owes(self):
        """Pass 1, survivor 1: an open entry for the key still owes its update."""
        self.future_keys("F2")
        self.entry(1, "F2 — handoff posted · waiting on operator", status="pending")
        self.assertTrue(owed.record("F2", "discussion", session=SESSION))
        verdict, _ = hold.pretooluse_decide(self.create("F2 — duplicate"))
        self.assertEqual(verdict, "deny")
        self.assertTrue(any(m.get("key") == "F2" for m in owed.markers(SESSION)))

    def test_a_task_create_naming_an_active_key_is_allowed(self):
        verdict, _ = hold.pretooluse_decide(self.create("F2000 — handoff posted · waiting on nothing"))
        self.assertEqual(verdict, "allow")
        self.future.assert_called_once_with("F2000")

    def test_a_failed_milestone_read_allows(self):
        self.future.side_effect = RuntimeError("gh timed out")
        verdict, _ = hold.pretooluse_decide(self.create("F1999 — filed · waiting on operator"))
        self.assertEqual(verdict, "allow")

    def test_a_rename_to_a_future_key_is_denied_and_a_kept_key_is_never_read(self):
        self.future_keys("F2")
        self.entry(1, "F1 — read thread", status="pending")
        self.entry(2, "F1 — review", status="pending")
        verdict, reason = hold.pretooluse_decide(self.edit(1, subject="F2 — read thread"))
        self.assertEqual(verdict, "deny")
        self.assertIn("R-0404", reason)
        self.future.reset_mock()
        verdict, _ = hold.pretooluse_decide(self.edit(2, subject="F1 — review the L2D"))
        self.assertEqual(verdict, "allow")
        self.future.assert_not_called()

    def test_a_keyless_entry_renamed_to_a_future_key_is_denied(self):
        self.future_keys("F2")
        self.entry(1, "memory fold", status="pending")
        verdict, _ = hold.pretooluse_decide(self.edit(1, subject="F2 — filed"))
        self.assertEqual(verdict, "deny")

    def test_reopening_a_completed_future_entry_is_denied(self):
        self.future_keys("F2")
        self.entry(1, "F2 — closed", status="completed")
        verdict, _ = hold.pretooluse_decide(self.edit(1, status="pending"))
        self.assertEqual(verdict, "deny")

    def test_a_keyless_or_completed_task_create_never_reads(self):
        self.assertEqual(hold.pretooluse_decide(self.create("memory fold"))[0], "allow")
        self.assertEqual(hold.pretooluse_decide(
            self.create("F1999 — closed", status="completed"))[0], "allow")
        self.future.assert_not_called()


class GhStub(Base):
    """harmonic-forge#2301: the real `future_milestone`, over a stubbed `gh` and a
    scratch `active_milestones`. `F` lists `@current-release`; `O` lists nothing."""

    def setUp(self):
        super().setUp()
        real = mock.patch.object(hold, "future_milestone", REAL_FUTURE_MILESTONE)
        real.start()
        self.addCleanup(real.stop)
        active = mock.patch.object(hold, "_active_entries",
                                   side_effect=lambda repo: self.active[repo])
        self.entries = active.start()
        self.addCleanup(active.stop)
        self.active = {"vitalharmony/harmonic-forge": ("@current-release",),
                       "vitalharmony/openclaw-projects": ()}
        self.issues = {"F33": "open\t3.3", "F35": "open\t3.5", "F36": "open\t3.5",
                       "F1": "open\tLater", "F2": "open\t", "F3": "closed\t3.5",
                       "O1": "open\tLater", "O35": "open\t3.5"}
        self.open = ["3.5", "Later", "3.3"]
        self.broken = set()
        self.calls = []
        run = mock.patch.object(hold.subprocess, "run", side_effect=self.gh)
        run.start()
        self.addCleanup(run.stop)

    def gh(self, argv, **kw):
        path, jq = argv[2], argv[4]
        kind = ("milestones" if "/milestones" in path else
                "state" if "updated_at" in jq else "issue")
        self.calls.append((kind, path, kw["timeout"]))
        if kind in self.broken:
            raise subprocess.TimeoutExpired("gh", kw["timeout"])
        if kind == "milestones":
            out = json.dumps(self.open)
        else:
            letter = "O" if "openclaw" in path else "F"
            out = self.issues[letter + path.rsplit("/", 1)[1]]
            if kind == "state":
                out = out.partition("\t")[0] + "\t2026-12-30T00:00:00Z"
        return subprocess.CompletedProcess(argv, 0, out + "\n", "")

    def create(self, key):
        return hold.pretooluse_decide(FutureRefusal.create(f"{key} — filed · waiting on Lane 1"))

    def remove(self, key, status="deleted"):
        self.entry(1, f"{key} — handoff posted · waiting on Lane 1", status="pending")
        return hold.pretooluse_decide(self.update(1, status))[0]

    def owe(self, key):
        self.assertTrue(owed.record(key, "handoff", session=SESSION))

    def owes(self, key):
        return any(m.get("key") == key for m in owed.markers(SESSION))


class FutureIssues(GhStub):
    def test_creation_follows_the_current_release(self):
        """Acceptance 1."""
        verdict, reason = self.create("F35")
        self.assertEqual(verdict, "deny")
        self.assertIn("open issue in 3.5, and the current release is 3.3", reason)
        self.assertEqual(self.create("F33"), ("allow", ""))
        for key in ("F2", "F3"):  # no milestone, closed
            self.assertEqual(self.create(key), ("allow", ""), key)

    def test_later_is_refused_in_every_repo_with_no_second_read(self):
        for key in ("F1", "O1"):
            self.calls.clear()
            verdict, reason = self.create(key)
            self.assertEqual(verdict, "deny", key)
            self.assertIn("open issue in Later:", reason)
            self.assertEqual([c[0] for c in self.calls], ["issue"])

    def test_a_rename_and_a_reopen_are_refused(self):
        self.entry(1, "memory fold", status="pending")
        self.assertEqual(hold.pretooluse_decide(
            FutureRefusal.edit(1, subject="F35 — read", metadata={"owner": "lane1"}))[0], "deny")
        self.entry(2, "F35 — closed", status="completed")
        self.assertEqual(hold.pretooluse_decide(FutureRefusal.edit(2, status="pending"))[0], "deny")

    def test_stop_drops_a_future_marker_and_keeps_a_current_one(self):
        """Acceptance 2."""
        self.owe("F35")
        self.assertEqual(hold.stop_decide(self.stop()), ("allow", ""))
        self.assertFalse(self.owes("F35"))
        self.owe("F35")
        self.owe("F33")
        verdict, reason = hold.stop_decide(self.stop())
        self.assertEqual(verdict, "block")
        self.assertIn("F33", reason)
        self.assertNotIn("F35", reason)

    def test_stop_keeps_the_marker_of_a_key_with_an_open_entry(self):
        self.entry(1, "F35 — handoff posted · waiting on Lane 2", status="pending", owner="lane2")
        self.owe("F35")
        self.assertEqual(hold.stop_decide(self.stop())[0], "block")
        self.assertTrue(self.owes("F35"))
        self.assertEqual(self.calls, [])

    def test_a_future_entry_leaves_without_park(self):
        """Acceptance 3."""
        import park_grant
        for status in ("deleted", "completed"):
            with self.subTest(status=status), \
                    mock.patch.object(park_grant, "usable", return_value=True), \
                    mock.patch.object(park_grant, "consume") as consume:
                self.assertEqual(self.remove("F35", status), "allow")
                consume.assert_not_called()
            self.assertEqual(self.remove("F33", status), "deny")

    def test_renaming_a_future_entry_away_stays_refused(self):
        self.entry(1, "F35 — handoff posted", status="pending")
        self.assertEqual(hold.pretooluse_decide(self.update(1, None, subject="other"))[0], "deny")

    def test_a_removal_leaves_the_marker_until_the_entry_is_gone(self):
        self.owe("F35")
        self.assertEqual(self.remove("F35"), "allow")
        self.assertTrue(self.owes("F35"))
        self.assertEqual(hold.stop_decide(self.stop())[0], "block")  # the update failed
        (self.tasks / "1.json").unlink()
        self.assertEqual(hold.stop_decide(self.stop()), ("allow", ""))

    def test_the_issue_comes_back_when_its_release_is_current(self):
        """Acceptance 4."""
        self.assertEqual(self.create("F35")[0], "deny")
        self.open = ["3.5", "Later"]
        self.assertEqual(self.create("F35"), ("allow", ""))
        self.owe("F35")
        self.assertEqual(hold.stop_decide(self.stop())[0], "block")

    def assert_treated_as_current(self, key="F35"):
        self.assertEqual(self.create(key)[0], "allow")
        self.assertEqual(self.remove(key), "deny")
        (self.tasks / "1.json").unlink()
        self.owe(key)
        self.assertEqual(hold.stop_decide(self.stop())[0], "block")
        self.assertTrue(self.owes(key))

    def test_a_failed_read_leaves_todays_rule(self):
        """Acceptance 5."""
        for kind in ("issue", "milestones"):
            with self.subTest(kind=kind):
                self.broken = {kind}
                self.assert_treated_as_current()

    def test_an_unreadable_manifest_leaves_todays_rule(self):
        self.entries.side_effect = RuntimeError("cannot read projects.toml")
        self.assert_treated_as_current()

    def test_no_open_release_leaves_todays_rule(self):
        self.open = ["Later"]
        self.assert_treated_as_current()

    def test_an_answer_of_another_shape_leaves_todays_rule(self):
        for answer in ({"message": "x"}, [1], None):
            with self.subTest(answer=answer):
                self.open = answer
                self.assert_treated_as_current()

    def test_an_unread_task_list_clears_no_marker(self):
        self.owe("F35")
        with mock.patch.object(owed, "read_entries", side_effect=OSError("bad file")):
            self.assertEqual(hold.stop_decide(self.stop())[0], "block")
        with mock.patch.dict(os.environ, {owed.SHARED_LIST_ENV: "shared"}):
            self.assertEqual(hold.stop_decide(self.stop())[0], "block")
        self.assertTrue(self.owes("F35"))
        self.assertEqual(self.calls, [])

    def test_a_repo_that_lists_no_releases_has_only_later(self):
        """Acceptance 6."""
        self.assert_treated_as_current("O35")
        self.assertNotIn("milestones", [c[0] for c in self.calls])

    def test_the_worst_rename_and_removal_fit_the_hook_limit(self):
        """Acceptance 7."""
        self.entry(1, "F33 — read", status="pending")
        self.issues["F34"] = "open\t3.3"
        hold.pretooluse_decide(self.update(1, None, subject="F34 — read"))
        self.assertEqual([c[0] for c in self.calls], ["issue", "milestones", "state"])
        self.assertLessEqual(sum(c[2] for c in self.calls), 8)
        self.calls.clear()
        self.remove("F33")
        self.assertEqual([c[0] for c in self.calls], ["issue", "milestones", "state"])
        self.assertLessEqual(sum(c[2] for c in self.calls), 8)

    def test_one_stop_reads_each_repo_once_and_ends_at_its_deadline(self):
        for key in ("F35", "F36"):
            self.owe(key)
        self.assertEqual(hold.stop_decide(self.stop())[0], "allow")
        self.assertEqual(sorted(c[0] for c in self.calls), ["issue", "issue", "milestones"])
        self.calls.clear()
        clock = [100.0]

        def slow(argv, **kw):
            clock[0] += kw["timeout"]
            return self.gh(argv, **kw)
        for number in range(50, 60):
            self.issues[f"F{number}"] = "open\t3.5"
            self.owe(f"F{number}")
        with mock.patch.object(hold.subprocess, "run", side_effect=slow), \
                mock.patch.object(hold.time, "monotonic", side_effect=lambda: clock[0]):
            self.assertEqual(hold.stop_decide(self.stop())[0], "block")
        self.assertLessEqual(sum(c[2] for c in self.calls), hold.STOP_READS_SECONDS)
        self.assertEqual(hold.STOP_READS_SECONDS, 6)
        self.assertEqual(len(owed.markers(SESSION)), 8)  # two were reached

    def test_a_failed_milestones_read_is_not_repeated_in_one_stop(self):
        self.broken = {"milestones"}
        self.owe("F35")
        self.owe("F36")
        self.assertEqual(hold.stop_decide(self.stop())[0], "block")
        self.assertEqual([c[0] for c in self.calls].count("milestones"), 1)


class MilestoneRead(unittest.TestCase):
    """harmonic-forge#2000, #2301: `future_milestone`'s own reads."""

    def test_undecodable_output_raises_a_runtime_error(self):
        """harmonic-forge#2000 pass 1, survivor 2: never UnicodeDecodeError."""
        real = subprocess.run

        def bad_bytes(argv, **kw):
            return real([sys.executable, "-c", "import sys; sys.stdout.buffer.write(b'\\xff\\n')"],
                        **kw)

        with mock.patch.object(hold.subprocess, "run", side_effect=bad_bytes):
            with self.assertRaises(RuntimeError):
                hold.future_milestone("F1999")

    def test_a_failed_command_raises(self):
        done = subprocess.CompletedProcess([], 1, "open\tLater\n", "HTTP 404")
        with mock.patch.object(hold.subprocess, "run", return_value=done), \
                self.assertRaisesRegex(RuntimeError, "exit 1 HTTP 404"):
            hold.future_milestone("F1999")

    def test_another_accounts_milestone_is_never_read(self):
        """harmonic-forge#2033 AC2."""
        for key in ("K8", "P8"):
            with self.subTest(key=key), mock.patch.object(hold.subprocess, "run") as run, \
                    self.assertRaisesRegex(RuntimeError, "another account"):
                hold.future_milestone(key)
            run.assert_not_called()

    def test_the_active_entries_come_from_projects_toml(self):
        self.assertEqual(hold._active_entries("VitalHarmony/Harmonic-Forge"), ("@current-release",))
        self.assertEqual(hold._active_entries("vitalharmony/openclaw-projects"), ())
        with mock.patch.dict(os.environ, {"FORGE_PROJECTS_MANIFEST": "/nonexistent/projects.toml"}), \
                self.assertRaisesRegex(RuntimeError, "projects.toml"):
            hold._active_entries("vitalharmony/harmonic-forge")


class PayloadOnLag(Base):
    """harmonic-forge#2040: `stop_decide` passes the payload, so a lagging
    transcript's stale question (harmonic-forge#1983) does not let the turn end."""

    def test_a_stale_transcript_question_does_not_allow_over_the_payload(self):
        self.entry(1, "F2040 — implementing", status="in_progress")
        transcript = self.tmp / "lag.jsonl"
        transcript.write_text(json.dumps({"type": "assistant", "message": {"content": [
            {"type": "text", "text": "Should I merge F1418 now?"}]}}) + "\n", encoding="utf-8")
        payload = self.stop(transcript_path=str(transcript),
                            last_assistant_message="F502 merged.")
        self.assertEqual(hold.stop_decide(payload)[0], "block")


class CrashReachesTheCli(unittest.TestCase):
    """harmonic-forge#1613: each registered PreToolUse command, run as the CLI
    runs it, exits non-zero when a module it imports is broken, and carries the
    `onFailure` that turns that into a refusal."""

    PAYLOADS = {"TaskUpdate": {"taskId": "1", "status": "deleted"},
                "TaskCreate": {"subject": "F1 — x", "description": "y"}}

    def rows(self) -> list[tuple[str, str, dict]]:
        """(file, matcher, handler) for every PreToolUse tasklist_hold handler."""
        return [(path.name, block["matcher"], handler)
                for path in (ROOT / ".claude" / "settings.json", ROOT / "tools" / "lane" / "lane_hooks.json")
                for block in json.loads(path.read_text(encoding="utf-8"))["hooks"]["PreToolUse"]
                for handler in block["hooks"] if "tasklist_hold.py" in handler["command"]]

    def run_row(self, command: str, tool: str, broken: str | None) -> subprocess.CompletedProcess:
        """`command` through `sh -c` against a scratch forge root whose `broken`
        module does not import."""
        with tempfile.TemporaryDirectory() as home:
            hooks = Path(home) / "harmonic-forge" / "tools" / "hooks"
            shutil.copytree(HOOKS, hooks, ignore=shutil.ignore_patterns("__pycache__", "test_*"))
            for tool_dir in (ROOT / "tools").iterdir():
                if tool_dir.is_dir() and tool_dir.name != "hooks":
                    (hooks.parent / tool_dir.name).symlink_to(tool_dir)
            if broken:
                (hooks / broken).write_text("raise ImportError('broken')\n", encoding="utf-8")
            env = {k: v for k, v in os.environ.items() if not k.startswith("CLAUDE")}
            return subprocess.run(
                ["sh", "-c", command.replace("@FORGE_ROOT@", "${HOME}/harmonic-forge")],
                input=json.dumps({"hook_event_name": "PreToolUse", "tool_name": tool, "session_id": SESSION,
                                  "tool_input": self.PAYLOADS[tool]}),
                capture_output=True, text=True, timeout=30, env=dict(env, HOME=home, LANE="1"))

    def test_the_three_handlers_are_found(self):
        self.assertEqual(sorted((name, matcher) for name, matcher, _h in self.rows()),
                         [("lane_hooks.json", "TaskCreate"), ("lane_hooks.json", "TaskUpdate"),
                          ("settings.json", "TaskUpdate")])

    def test_a_broken_import_fails_the_command_and_the_handler_blocks_on_it(self):
        for name, tool, handler in self.rows():
            with self.subTest(file=name, tool=tool):
                self.assertEqual(handler.get("onFailure"), "block")
                self.assertEqual(self.run_row(handler["command"], tool, None).returncode, 0)
                for module in ("tasklist_owed.py", "turn_question.py", "session_model.py"):
                    done = self.run_row(handler["command"], tool, module)
                    self.assertNotIn(done.returncode, (0, 2), f"{module}: {done.stderr}")
                    self.assertIn("ImportError: broken", done.stderr)


if __name__ == "__main__":
    unittest.main()
