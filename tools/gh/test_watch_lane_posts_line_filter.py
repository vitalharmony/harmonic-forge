#!/usr/bin/env python3
"""harmonic-forge#1713: the belt's line-kind rule (AC2/AC3), on the Monitor wake.

Epoch 2 (operator D5, sticky-wicket scope cut): the belt keeps main's
Monitor lifecycle and gains only this filter. `MainLoopWiring` runs `main()`
itself over a fake poll source: every external read is patched, the state
directory is a temp dir, and the loop's sleep decision raises, so the test
stops after the first poll.
"""
from __future__ import annotations

import datetime as dt
import io
import json
import os
import sys
import tempfile
import time
import unittest
from pathlib import Path
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parent))
import watch_lane_posts as wlp  # noqa: E402
sys.path.insert(0, str(Path(__file__).resolve().parent.parent / "lane"))
import belt_heartbeat  # noqa: E402,F401

REPO = "vitalharmony/harmonic-forge"
LEFT = f"{REPO}#12 left-queue-for-l2"
AHEAD = (f"{REPO}#12 branch feat/12-x is 3 commits ahead of origin/main "
         "with no completion posted")
AHEAD_SINCE = f"{REPO}#12 branch feat/12-x has 1 commit after its last completion"
AHEAD_REWORK = f"{REPO}#12 branch feat/12-x has rework since its last completion"
QUEUED = f"{REPO}#12 queued-for-l2 kind=handoff"
COMMENT = f"{REPO}#12 l1 — handoff posted https://example.invalid/c/1"
PRIMED = f"{REPO}#12 PRIMED at first arm, not announced: l1 — handoff (https://example.invalid/c/0)"
SESSION = "sess-1713"


class _TaskListCase(unittest.TestCase):
    """A fixture task list under a temp `TASKS_DIR`, and a key resolver that
    needs no projects.toml (`F<issue>`)."""

    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.tasks = Path(tmp.name)
        owed = wlp._tasklist_owed
        self.assertIsNotNone(owed, "tasklist_owed must import for these cases")
        env = {k: v for k, v in os.environ.items() if k != owed.SHARED_LIST_ENV}
        for p in (patch.object(owed, "TASKS_DIR", self.tasks),
                  patch.object(owed, "key_for", side_effect=lambda repo, issue: f"F{issue}"),
                  patch.dict(os.environ, env, clear=True)):
            p.start()
            self.addCleanup(p.stop)

    def entry(self, status="pending", owner=None, subject="F12 hold the issue", n=1,
              session=SESSION):
        base = self.tasks / session
        base.mkdir(parents=True, exist_ok=True)
        data = {"id": str(n), "subject": subject, "status": status}
        if owner is not None:
            data["metadata"] = {"owner": owner}
        (base / f"{n}.json").write_text(json.dumps(data), encoding="utf-8")

    def route(self, lines, lane="l2", session=SESSION):
        err = io.StringIO()
        with patch("sys.stderr", err):
            streamed = wlp.route_owed_lines(lines, lane, session=session)
        return streamed, err.getvalue()


class LeftQueueRule(_TaskListCase):
    """Test Case 2 (AC2): `left-queue-for-l2` streams only with an open entry."""

    def test_no_open_entry_goes_to_the_log(self):
        self.entry(status="completed")
        streamed, err = self.route([LEFT])
        self.assertEqual(streamed, [])
        self.assertIn(LEFT, err)

    def test_an_open_entry_streams(self):
        self.entry(status="pending", owner="lane2")
        self.assertEqual(self.route([LEFT])[0], [LEFT])

    def test_an_unnameable_store_streams(self):
        with patch.object(wlp._tasklist_owed, "task_store", return_value=(None, "x")):
            self.assertEqual(self.route([LEFT])[0], [LEFT])

    def test_an_empty_session_id_streams(self):
        self.assertEqual(self.route([LEFT], session="")[0], [LEFT])

    def test_an_unreadable_entry_streams(self):
        (self.tasks / SESSION).mkdir(parents=True)
        (self.tasks / SESSION / "1.json").write_text("{not json", encoding="utf-8")
        self.assertEqual(self.route([LEFT])[0], [LEFT])

    def test_no_tasklist_module_streams(self):
        with patch.object(wlp, "_tasklist_owed", None):
            self.assertTrue(wlp.line_streams(LEFT, "l2", []))

    def test_lane_3_routes_an_unheld_retraction_to_the_log(self):
        """Pass-2 #3: Lane 3 is governed exactly as Lane 2 is."""
        line = f"{REPO}#12 left-queue-for-l3"
        streamed, err = self.route([line], lane="l3")
        self.assertEqual(streamed, [])
        self.assertIn(f"to log, no owed task entry: {line}", err)
        self.entry(status="pending", owner="lane3")
        self.assertEqual(self.route([line], lane="l3")[0], [line])

    def test_lane_1_left_queue_is_not_governed(self):
        """Lane 1's retractions go to stderr upstream (harmonic-forge#1393)."""
        self.assertTrue(wlp.line_streams(f"{REPO}#12 left-queue-for-l1", "l1", []))


class BranchAheadRuleLane1(_TaskListCase):
    """Epoch-2 pass-1 #1: AC2 names no lane exemption, so Lane 1's
    branch-ahead lines follow the same rule as Lanes 2 and 3."""

    def test_lane_1_branch_ahead_with_no_entry_goes_to_the_log(self):
        self.assertEqual(self.route([AHEAD], lane="l1")[0], [])

    def test_lane_1_branch_ahead_waiting_on_lane_2_streams(self):
        self.entry(status="pending", owner="lane2")
        self.assertEqual(self.route([AHEAD], lane="l1")[0], [AHEAD])

    def test_lane_1_branch_ahead_on_its_own_entry_goes_to_the_log(self):
        self.entry(status="pending", owner="lane1")
        self.assertEqual(self.route([AHEAD], lane="l1")[0], [])


class BranchAheadRule(_TaskListCase):
    """Test Case 3 (AC2): a branch-ahead line streams only with an open entry
    owned by another lane, `l1` and `lane1` spellings alike."""

    def test_an_entry_owned_by_another_lane_streams(self):
        for owner in ("l1", "lane1", "L3", "lane3"):
            for line in (AHEAD, AHEAD_SINCE, AHEAD_REWORK):
                with self.subTest(owner=owner, line=line):
                    self.entry(owner=owner)
                    self.assertEqual(self.route([line])[0], [line])

    def test_an_entry_owned_by_this_lane_goes_to_the_log(self):
        for owner in ("lane2", "l2", "operator", None):
            with self.subTest(owner=owner):
                self.entry(owner=owner)
                streamed, err = self.route([AHEAD])
                self.assertEqual(streamed, [])
                self.assertIn(AHEAD, err)

    def test_no_entry_goes_to_the_log(self):
        self.assertEqual(self.route([AHEAD])[0], [])

    def test_every_since_completion_shape_is_governed(self):
        """Preclose 1: `_since_completion` returns "N commits after" or "rework
        since"; both shapes go to the log with no owed entry."""
        for line in (AHEAD_SINCE, AHEAD_REWORK):
            with self.subTest(line=line):
                self.assertEqual(self.route([line])[0], [])

    def test_the_branch_ahead_kind_governs_any_wording(self):
        """Preclose 1: `main()` routes `branch_ahead_lines`' output by kind, so a
        wording no pattern knows is still judged, not streamed by default."""
        novel = f"{REPO}#12 branch feat/12-x has moved in a way no regex names"
        err = io.StringIO()
        with patch("sys.stderr", err):
            streamed = wlp.route_owed_lines([novel], "l2", session=SESSION, kind=wlp.BRANCH_AHEAD)
        self.assertEqual(streamed, [])
        self.entry(owner="lane1")
        with patch("sys.stderr", io.StringIO()):
            streamed = wlp.route_owed_lines([novel], "l2", session=SESSION, kind=wlp.BRANCH_AHEAD)
        self.assertEqual(streamed, [novel])

    def test_a_completed_entry_owned_by_another_lane_goes_to_the_log(self):
        self.entry(status="completed", owner="lane1")
        self.assertEqual(self.route([AHEAD])[0], [])


class NeverSuppressed(_TaskListCase):
    """Test Case 4 (AC3): queued-for and comment-watch lines stream with no task
    entry; any governed line for an `in_progress` entry streams."""

    def test_queued_for_and_comment_watch_lines_stream_with_no_entry(self):
        for lane in ("l2", "l3"):
            with self.subTest(lane=lane):
                lines = [QUEUED, COMMENT]
                self.assertEqual(self.route(lines, lane=lane)[0], lines)

    def test_a_priming_line_is_never_filtered(self):
        """AC3: the first-arm PRIMED line names owed markers (harmonic-forge#697
        AC4), so no lane's filter routes it to the log."""
        for lane in ("l1", "l2", "l3"):
            with self.subTest(lane=lane):
                streamed, err = self.route([QUEUED, PRIMED, COMMENT], lane=lane)
                self.assertEqual(streamed, [QUEUED, PRIMED, COMMENT])
                self.assertNotIn(PRIMED, err)

    def test_an_in_progress_entry_streams_a_branch_ahead_line(self):
        self.entry(status="in_progress", owner="lane2")
        self.assertEqual(self.route([AHEAD])[0], [AHEAD])

    def test_an_in_progress_entry_streams_a_left_queue_line(self):
        self.entry(status="in_progress")
        self.assertEqual(self.route([LEFT])[0], [LEFT])

    def test_mixed_lines_keep_their_order(self):
        self.entry(owner="lane1")
        lines = [QUEUED, LEFT, AHEAD, COMMENT]
        self.assertEqual(self.route(lines)[0], lines)


class NoticesPerBelt(unittest.TestCase):
    """D85 item 5 (pass-2 #2): two scoped belts of one lane keep separate notice
    stores, so neither prunes the other's keys as out of scope."""

    def test_two_scoped_belts_of_one_lane_do_not_prune_each_other(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        hrse = "vitalharmony/hrse"
        with patch.object(wlp, "_BELT_STATE", Path(tmp.name)):
            forge_store = wlp._branch_notices_path("l1", "vh", REPO)
            hrse_store = wlp._branch_notices_path("l1", "vh", hrse)
        self.assertNotEqual(forge_store, hrse_store)
        self.assertEqual(forge_store.name,
                         f"branch-ahead-notified-{belt_heartbeat.key('l1', 'vh', REPO)}.json")
        with patch.object(wlp, "branch_ahead_without_completion",
                          side_effect=lambda path, repo, issue: f"{repo}#{issue} branch b has "
                                                                "rework since its last completion"), \
                patch.object(wlp, "_run_git", return_value="abc123"), \
                patch.object(wlp, "_worktree_branch", return_value="b"):
            first = wlp.branch_ahead_lines([("/wt/forge", (REPO, 12), "ok")], {}, forge_store)
            wlp.branch_ahead_lines([("/wt/hrse", (hrse, 5), "ok")], {}, hrse_store)
            again = wlp.branch_ahead_lines([("/wt/forge", (REPO, 12), "ok")], {}, forge_store)
        self.assertEqual(len(first), 1)
        self.assertEqual(len(wlp._load_notices(forge_store)), 1)
        self.assertEqual(again, [], "the forge belt's notice survived the hrse belt's poll")

    def test_a_first_store_is_seeded_from_the_legacy_lane_store(self):
        """Fix C: a HEAD announced under the per-lane store is not announced
        again after the rename; only this belt's keys are carried, and the
        legacy file is left for sibling belts."""
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        key = f"{REPO}#12|b|abc123"
        with patch.object(wlp, "_BELT_STATE", Path(tmp.name)):
            legacy = wlp._legacy_notices_path("l1")
            legacy.write_text(json.dumps({key: "/wt/forge", "o/other#1|b|x": "/wt/other"}))
            store = wlp._branch_notices_path("l1", "vh", REPO)
            with patch.object(wlp, "branch_ahead_without_completion",
                              side_effect=lambda path, repo, issue: f"{repo}#{issue} ahead"), \
                    patch.object(wlp, "_run_git", return_value="abc123"), \
                    patch.object(wlp, "_worktree_branch", return_value="b"):
                lines = wlp.branch_ahead_lines([("/wt/forge", (REPO, 12), "ok")], {}, store,
                                               legacy_path=legacy, scope=REPO)
            self.assertEqual(lines, [])
            self.assertEqual(wlp._load_notices(store), {key: "/wt/forge"})
            self.assertTrue(legacy.exists())


class RecentOfferIsHeld(_TaskListCase):
    """Preclose 3: a retraction for an item offered within the re-offer window
    streams although the lane has not written its task entry yet, and the
    offer's age is read before `queue_cycle` removes the record."""

    BODY = "body\n<!-- l1-post v1; kind=ready-for-l3; posted-by=LANE-unset -->"
    GONE = "## Lane 3 Gate Results — PASS"
    HRSE = "vitalharmony/hrse"
    T0 = 1_800_000_000.0

    def _cycle(self, offers, comments, now_ts, recent):
        with patch.object(wlp, "_fetch_all_comments", side_effect=lambda r, i: comments), \
                patch.object(wlp, "_issue_meta", return_value=("open", set())), \
                patch("sys.stderr", io.StringIO()):
            _, lines, _ = wlp.queue_cycle(
                [self.HRSE], "l3", {}, "t", candidate_pairs={(self.HRSE, 1530)},
                offers=offers, session=(4242, 1), now_ts=now_ts, recent_retracted=recent)
        return lines

    def _offered_at(self, offered_ts, retract_ts):
        path = self.tasks / "offered.json"
        offers = wlp.OfferState(path, now=offered_ts)
        self.assertEqual(len(self._cycle(offers, [{"id": 11, "body": self.BODY}],
                                         offered_ts, set())), 1)
        recent: set = set()
        lines = self._cycle(offers,
                            [{"id": 11, "body": self.BODY}, {"id": 12, "body": self.GONE}],
                            retract_ts, recent)
        self.assertEqual(lines, [f"{self.HRSE}#1530 left-queue-for-l3"])
        self.assertIsNone(offers.get((self.HRSE, 1530)), "the record is still consumed")
        return recent

    def test_a_retraction_inside_the_window_is_reported_recent(self):
        self.assertEqual(self._offered_at(self.T0, self.T0 + 600), {(self.HRSE, 1530)})

    def test_a_retraction_past_the_window_is_not(self):
        self.assertEqual(
            self._offered_at(self.T0, self.T0 + wlp.REOFFER_INTERVAL_S + 1), set())

    def test_a_held_retraction_streams_with_no_task_entry(self):
        line = f"{REPO}#12 left-queue-for-l2"
        with patch("sys.stderr", io.StringIO()):
            self.assertEqual(wlp.route_owed_lines([line], "l2", session=SESSION,
                                                  held={(REPO, 12)}), [line])
            self.assertEqual(wlp.route_owed_lines([line], "l2", session=SESSION,
                                                  held={(REPO, 13)}), [])


class CurrentSessionOnly(_TaskListCase):
    """Preclose 7: the task list is judged only while the claude process's own
    session record still names the launch session; otherwise it is unreadable
    and the line streams."""

    PID = 4242

    def setUp(self):
        super().setUp()
        self.sessions = self.tasks / "_sessions"
        self.sessions.mkdir()
        for p in (patch.object(wlp, "CLAUDE_SESSIONS_DIR", self.sessions),
                  patch.object(wlp, "_nearest_session_pid", return_value=self.PID),
                  patch.dict(os.environ, {"CLAUDE_CODE_SESSION_ID": SESSION})):
            p.start()
            self.addCleanup(p.stop)
        self.entry(status="completed")  # the launch session's list exists, no open entry

    def record(self, session_id, pid=PID):
        (self.sessions / f"{self.PID}.json").write_text(
            json.dumps({"pid": pid, "sessionId": session_id}), encoding="utf-8")

    def routed(self):
        with patch("sys.stderr", io.StringIO()):
            return wlp.route_owed_lines([LEFT], "l2")

    def test_the_launch_session_still_current_is_judged(self):
        self.record(SESSION)
        self.assertEqual(wlp.verified_session_id(), SESSION)
        self.assertEqual(self.routed(), [])

    def test_a_cleared_session_streams(self):
        self.record("sess-after-clear")
        self.assertIsNone(wlp.verified_session_id())
        self.assertEqual(self.routed(), [LEFT])

    def test_no_or_foreign_record_streams(self):
        self.assertEqual(self.routed(), [LEFT])
        self.record(SESSION, pid=self.PID + 1)
        self.assertEqual(self.routed(), [LEFT])
        (self.sessions / f"{self.PID}.json").write_text("{not json", encoding="utf-8")
        self.assertEqual(self.routed(), [LEFT])

    def test_no_claude_ancestor_streams(self):
        self.record(SESSION)
        with patch.object(wlp, "_nearest_session_pid", return_value=None):
            self.assertEqual(self.routed(), [LEFT])


class LoggedNoticeIsNotAnnounced(unittest.TestCase):
    """Preclose 8: a branch-ahead notice routed to the log is not recorded as
    announced, so a later poll streams it once it is owed."""

    def test_only_a_streamed_notice_is_persisted(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        notices = Path(tmp.name) / "notices.json"
        resolutions = [("/no/such/wt", (REPO, 12), "ok")]
        last_ahead: dict = {}
        with patch.object(wlp, "branch_ahead_without_completion", return_value=AHEAD_REWORK):
            first = wlp.branch_ahead_lines(resolutions, last_ahead, notices, route=lambda ls: [])
            self.assertEqual(first, [])
            self.assertEqual(wlp._load_notices(notices), {})
            second = wlp.branch_ahead_lines(resolutions, last_ahead, notices,
                                            route=lambda ls: list(ls))
            self.assertEqual(second, [AHEAD_REWORK])
            self.assertEqual(len(wlp._load_notices(notices)), 1)
            third = wlp.branch_ahead_lines(resolutions, last_ahead, notices,
                                           route=lambda ls: list(ls))
            self.assertEqual(third, [], "a streamed notice is announced once")


class OneLinePerNoticeKey(unittest.TestCase):
    """harmonic-forge#1745: two worktree paths sharing one notice key print
    the branch-ahead line once per poll, and the key is recorded for every
    sharing path only after routing. `_run_git` and `_worktree_branch` are
    stubbed so the key is `repo#issue|branch|head`, never the report text."""

    PATHS = [("/wt/a", (REPO, 12), "ok"), ("/wt/b", (REPO, 12), "ok")]

    def _poll(self, resolutions, last_ahead, route):
        with patch.object(wlp, "branch_ahead_without_completion", return_value=AHEAD_REWORK), \
                patch.object(wlp, "_run_git", return_value="abc123"), \
                patch.object(wlp, "_worktree_branch", return_value="feat/12-x"):
            return wlp.branch_ahead_lines(resolutions, last_ahead, None, route=route)

    def test_two_paths_with_one_key_print_one_line(self):
        last_ahead: dict = {}
        self.assertEqual(self._poll(self.PATHS, last_ahead, lambda ls: list(ls)), [AHEAD_REWORK])
        key = f"{REPO}#12|feat/12-x|abc123"
        self.assertEqual(last_ahead, {"/wt/a": key, "/wt/b": key})
        self.assertEqual(self._poll(self.PATHS, last_ahead, lambda ls: list(ls)), [])

    def test_a_logged_key_records_neither_path(self):
        """Both paths held an earlier key; a logged key forgets it on every
        sharing path, so the next poll judges both again."""
        last_ahead: dict = {"/wt/a": "older", "/wt/b": "older"}
        self.assertEqual(self._poll(self.PATHS, last_ahead, lambda ls: []), [])
        self.assertEqual(last_ahead, {})

    def test_a_logged_key_streams_later_from_one_path(self):
        """AC3: logged with both paths, then only path B resolves and
        streams: exactly one line."""
        last_ahead: dict = {}
        self.assertEqual(self._poll(self.PATHS, last_ahead, lambda ls: []), [])
        self.assertEqual(self._poll(self.PATHS[1:], last_ahead, lambda ls: list(ls)), [AHEAD_REWORK])


class MainLoopWiring(unittest.TestCase):
    """Preclose 5: `main()` itself, over a fake poll source, for a Lane 2 belt.
    `sleep_before_next_poll` raises `_Slept` after the first poll, so no test
    can loop."""

    class _Slept(Exception):
        pass

    WT = "/no/such/worktree"

    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.tmp = Path(tmp.name)
        self.argv = list(next(e for e in wlp.CANONICAL_BELTS["2"]
                              if e["workspace"] == "vh")["argv"])
        self.lock_kwargs: dict = {}

    def _run(self, queue_lines=(), ahead=None, extra=(), entries=None, queue_effect=None):
        def fake_queue_cycle(repos, mode, last_queue, now, **kw):
            if queue_effect is not None:
                return queue_effect(kw)
            return {}, list(queue_lines), set(repos)

        def fake_lock(*args, **kwargs):
            self.lock_kwargs = kwargs
            return None

        patches = [
            patch.object(wlp, "_BELT_STATE", self.tmp),
            patch.object(wlp, "_session_workspace", return_value="vh"),
            patch.object(sys, "argv", ["watch_lane_posts.py", *self.argv]),
            patch.object(wlp, "assert_identity"),
            patch.object(wlp, "_check_git_staleness"),
            patch.object(wlp, "_acquire_belt_lock", side_effect=fake_lock),
            patch.object(wlp, "session_identity", return_value=(4242, 1)),
            patch.object(wlp, "drop_closed_targets",
                         return_value=[(self.WT, (REPO, 12), "ok")] if ahead else []),
            patch.object(wlp, "branch_ahead_without_completion", return_value=ahead),
            patch.object(wlp, "read_queue_candidates", return_value=set()),
            patch.object(wlp, "read_watched_discussion_candidates", return_value={}),
            patch.object(wlp, "split_live_discussion_candidates", return_value=(set(), set())),
            patch.object(wlp, "comment_watch_cycle", return_value=([], False)),
            patch.object(wlp, "deliver_comment_lines"),
            patch.object(wlp, "queue_cycle", side_effect=fake_queue_cycle),
            patch.object(wlp, "write_poll_heartbeat", return_value=True),
            patch.object(wlp, "announce_afk_idle_cutoff", return_value=False),
            patch.object(wlp, "_session_task_entries", return_value=entries),
            patch.object(wlp._tasklist_owed, "key_for", side_effect=lambda r, i: f"F{i}"),
            # The loop's own sleep decision, reached only after the exit check;
            # any other sleep (enumeration retries) returns at once.
            patch.object(wlp, "sleep_before_next_poll", side_effect=self._Slept),
            patch.object(wlp.time, "sleep"),
            patch.dict(os.environ, {"LANE": "2"}),
            *extra,
        ]
        out, err = io.StringIO(), io.StringIO()
        patches += [patch("sys.stdout", out), patch("sys.stderr", err)]
        for p in patches:
            p.start()
        try:
            try:
                outcome = wlp.main()
            except SystemExit as exc:
                outcome = ("exit", exc.code)
            except self._Slept:
                outcome = "kept-polling"
        finally:
            for p in reversed(patches):
                p.stop()
        return outcome, out.getvalue(), err.getvalue()

    # Preclose 5: route_owed_lines at both call sites.
    def test_an_unheld_retraction_goes_to_stderr(self):
        outcome, out, err = self._run(queue_lines=[LEFT], entries=[])
        self.assertEqual(outcome, "kept-polling", err)
        self.assertNotIn(LEFT, out)
        self.assertIn(f"to log, no owed task entry: {LEFT}", err)

    def test_an_unheld_branch_ahead_line_goes_to_stderr(self):
        outcome, out, err = self._run(ahead=AHEAD_REWORK, entries=[])
        self.assertEqual(outcome, "kept-polling", err)
        self.assertNotIn(AHEAD_REWORK, out)
        self.assertIn(f"to log, no owed task entry: {AHEAD_REWORK}", err)

    def test_an_owed_branch_ahead_line_streams(self):
        entry = {"id": "1", "subject": "F12 x", "status": "pending",
                 "metadata": {"owner": "lane1"}}
        outcome, out, err = self._run(ahead=AHEAD_REWORK, entries=[entry])
        self.assertEqual(outcome, "kept-polling", err)
        self.assertEqual(out.splitlines(), [AHEAD_REWORK])

    def test_a_recently_offered_retraction_streams(self):
        """Preclose 3 at the call site: `main()` hands `queue_cycle`'s recent set
        to the router."""
        def effect(kw):
            kw["recent_retracted"].add((REPO, 12))
            return {}, [LEFT], {REPO}
        outcome, out, err = self._run(queue_effect=effect, entries=[])
        self.assertEqual(outcome, "kept-polling", err)
        self.assertEqual(out.splitlines(), [LEFT])

    def test_a_queued_line_is_never_filtered(self):
        outcome, out, err = self._run(queue_lines=[QUEUED], entries=[])
        self.assertEqual(out.splitlines(), [QUEUED], err)

    def test_a_priming_line_reaches_stdout(self):
        """AC3 through main(): the first-arm PRIMED line, which names owed
        markers, reaches the stream as on main."""
        extra = (patch.object(wlp, "comment_watch_cycle", return_value=([PRIMED], False)),
                 patch.object(wlp, "deliver_comment_lines",
                              side_effect=lambda lines, *a, **k: [print(l) for l in lines]))
        outcome, out, err = self._run(extra=extra, entries=[])
        self.assertIn(PRIMED, out.splitlines(), err)

    def test_main_seeds_the_per_belt_store_from_the_legacy_one(self):
        """Epoch-1 P2 #3: `main()` passes the per-lane store as `legacy_path`
        and its own scope, so a belt's first poll never re-announces a HEAD the
        per-lane store already holds."""
        seen = {}
        real = wlp.branch_ahead_lines

        def spy(*args, **kwargs):
            seen.update(kwargs)
            return real(*args, **kwargs)
        extra = (patch.object(wlp, "branch_ahead_lines", side_effect=spy),)
        self._run(ahead=AHEAD_REWORK, entries=[], extra=extra)
        self.assertEqual(seen.get("legacy_path"), self.tmp / "branch-ahead-notified-l2.json")
        self.assertEqual(seen.get("scope"), "all")


if __name__ == "__main__":
    unittest.main()
