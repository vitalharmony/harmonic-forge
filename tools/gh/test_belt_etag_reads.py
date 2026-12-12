"""harmonic-forge#1393 AC2/AC3: the belt's issue and thread reads are conditional, the page
count comes from the issue's `comments`, and `_fetch_comments` filters the shared thread.

Two layers: the first class fakes `_etag_cache.conditional_get` (thread shape and delivery);
the second runs the real cache and `gh_as_raw` against a fake GitHub (what goes on the wire).
"""
import contextlib
import io
import json
import os
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parent))
import _etag_cache  # noqa: E402
import watch_lane_posts  # noqa: E402
from test_etag_cache import FakeGitHub  # noqa: E402

REPO = "vitalharmony/harmonic-forge"


def comment(i, updated="2026-11-18T00:00:00Z"):
    return {"id": i, "body": f"c{i}", "created_at": "2026-11-17T00:00:00Z", "updated_at": updated}


class ThreadShapeTests(unittest.TestCase):
    """`_fetch_all_comments` against a faked `conditional_get`."""

    def setUp(self):
        self.addCleanup(watch_lane_posts._end_tick_reads)
        self.addCleanup(watch_lane_posts._ISSUE_COMMENTS.clear)
        # harmonic-forge#1831: the hold streak survives ticks, so no test inherits one
        watch_lane_posts._SHORT_STREAK.clear()
        watch_lane_posts._SHORT_ANNOUNCED.clear()
        self.addCleanup(watch_lane_posts._SHORT_STREAK.clear)
        self.addCleanup(watch_lane_posts._SHORT_ANNOUNCED.clear)
        # harmonic-forge#1831 reforge: no store unless a test loads one (a belt's `_main`
        # sets it), and none leaks out of a test that does.
        held_path = mock.patch.object(watch_lane_posts, "_SHORT_ANNOUNCED_PATH", None)
        held_path.start()
        self.addCleanup(held_path.stop)
        self.paths = []

    def thread(self, count, pages, *, issue_status=200):
        """Run one tick's thread read. `pages` maps page number -> list of comments."""
        Response = _etag_cache.Response
        self.paths = []

        def cond(account, path, counter=None):
            self.paths.append(path)
            if "/comments" in path:
                n = int(path.rsplit("page=", 1)[1])
                return Response(200, json.dumps(pages.get(n, [])), False)
            body = json.dumps({"state": "open", "labels": [], "milestone": None, "comments": count})
            return Response(issue_status, body, issue_status == 304)

        watch_lane_posts._reset_tick_reads()
        with mock.patch.object(_etag_cache, "conditional_get", side_effect=cond):
            return watch_lane_posts._fetch_all_comments(REPO, 1)

    def pages_read(self):
        return [p for p in self.paths if "/comments" in p]

    def test_an_empty_thread_reads_no_page(self):
        self.assertEqual(self.thread(0, {}), [])
        self.assertEqual(self.pages_read(), [])

    def test_the_page_count_comes_from_the_issues_comment_count(self):
        got = self.thread(101, {1: [comment(i) for i in range(1, 101)], 2: [comment(101)]})
        self.assertEqual([c["id"] for c in got], list(range(1, 102)))
        # harmonic-forge#1833: a multi-page thread is read in two passes
        self.assertEqual(len(self.pages_read()), 4)
        self.assertEqual({p.rsplit("page=", 1)[1] for p in self.pages_read()}, {"1", "2"})

    def test_exactly_100_comments_is_one_page_and_101_opens_page_2(self):
        self.thread(100, {1: [comment(i) for i in range(1, 101)]})
        self.assertEqual(len(self.pages_read()), 1)
        self.thread(101, {1: [comment(i) for i in range(1, 101)], 2: [comment(101)]})
        # harmonic-forge#1833: two passes of pages 1 and 2
        self.assertEqual(len(self.pages_read()), 4)
        self.assertEqual({p.rsplit("page=", 1)[1] for p in self.pages_read()}, {"1", "2"})

    def test_pages_are_read_even_when_the_issue_read_is_a_304(self):
        """An edit changes a page's ETag but not the issue's (measured on harmonic-forge#1393)."""
        edited = comment(1, updated="2026-11-18T09:00:00Z")
        got = self.thread(1, {1: [edited]}, issue_status=304)
        self.assertEqual(got[0]["updated_at"], "2026-11-18T09:00:00Z")
        self.assertEqual(len(self.pages_read()), 1)

    def test_a_comment_added_between_two_page_reads_is_neither_lost_nor_doubled(self):
        # the count said 200 (two pages); a comment lands before page 2 is read, shifting
        # nothing on page 1 and adding a 201st that the next tick's count will pick up
        first = self.thread(200, {1: [comment(i) for i in range(1, 101)],
                                  2: [comment(i) for i in range(101, 201)]})
        self.assertEqual([c["id"] for c in first], list(range(1, 201)))
        second = self.thread(201, {1: [comment(i) for i in range(1, 101)],
                                   2: [comment(i) for i in range(101, 201)], 3: [comment(201)]})
        ids = [c["id"] for c in second]
        self.assertEqual(ids, list(range(1, 202)))
        self.assertEqual(len(ids), len(set(ids)))

    def test_a_comment_deleted_between_two_page_reads_is_not_delivered_twice(self):
        # page 1 was read as 1..100, then comment 50 was deleted, so page 2 now starts at 100;
        # the issue's count is the post-deletion 199 (harmonic-forge#1830: a read that never
        # matches its count is a failed read, so the count here is the consistent one)
        got = self.thread(199, {1: [comment(i) for i in range(1, 101)],
                                2: [comment(i) for i in range(100, 200)]})
        ids = [c["id"] for c in got]
        self.assertEqual(len(ids), len(set(ids)))
        self.assertEqual(ids[:100], list(range(1, 101)))

    def test_a_comment_deleted_from_page_1_of_a_101_comment_thread(self):
        before = self.thread(101, {1: [comment(i) for i in range(1, 101)], 2: [comment(101)]})
        self.assertEqual(len(before), 101)
        # comment 1 deleted: the count shrinks to 100, one page, every boundary has moved
        after = self.thread(100, {1: [comment(i) for i in range(2, 102)]})
        ids = [c["id"] for c in after]
        self.assertEqual(ids, list(range(2, 102)))
        self.assertEqual(len(self.pages_read()), 1)

    def test_a_deletion_between_page_reads_re_reads_the_shifted_pages(self):
        """The count said 101 (two pages); a page-1 comment is deleted after page 1 is read, so
        comment 101 moves onto the already-read page 1 and page 2 comes back empty."""
        Response = _etag_cache.Response
        state = {"deleted": False, "issue_reads": 0}

        def cond(account, path, counter=None):
            if "/comments" in path:
                n = int(path.rsplit("page=", 1)[1])
                if not state["deleted"]:
                    state["deleted"] = n == 1          # the deletion lands right after page 1
                    return Response(200, json.dumps([comment(i) for i in range(1, 101)]) if n == 1
                                    else json.dumps([comment(101)]), False)
                page = {1: [comment(i) for i in range(2, 102)], 2: []}[n]
                return Response(200, json.dumps(page), False)
            state["issue_reads"] += 1
            count = 100 if state["deleted"] else 101
            return Response(200, json.dumps({"state": "open", "labels": [], "milestone": None,
                                             "comments": count}), False)
        watch_lane_posts._reset_tick_reads()
        with mock.patch.object(_etag_cache, "conditional_get", side_effect=cond):
            got = watch_lane_posts._fetch_all_comments(REPO, 1)
        ids = [c["id"] for c in got]
        self.assertIn(101, ids, "the comment that shifted across the page boundary must not be lost")
        self.assertEqual(len(ids), len(set(ids)))
        self.assertEqual(state["issue_reads"], 2, "the count is refreshed once after the mismatch")

    def test_a_thread_that_stays_inconsistent_is_a_failed_read_and_not_memoized(self):
        # harmonic-forge#1830: a thread still short after the refreshed re-read is
        # None (a failed read every caller holds on), never the short list, with one
        # stderr note naming the repo, issue and both counts.
        Response = _etag_cache.Response

        def cond(account, path, counter=None):
            if "/comments" in path:
                return Response(200, json.dumps([comment(1)]), False)
            return Response(200, json.dumps({"state": "open", "labels": [], "milestone": None,
                                             "comments": 5}), False)
        watch_lane_posts._reset_tick_reads()
        err, out = io.StringIO(), io.StringIO()
        with mock.patch.object(_etag_cache, "conditional_get", side_effect=cond), \
                contextlib.redirect_stderr(err), contextlib.redirect_stdout(out):
            got = watch_lane_posts._fetch_all_comments(REPO, 1)
        self.assertIsNone(got)
        self.assertNotIn((REPO, 1), watch_lane_posts._TICK_THREADS)
        self.assertEqual(out.getvalue(), "", "one held tick prints no stdout line (harmonic-forge#1831)")
        notes = [ln for ln in err.getvalue().splitlines() if "thread read short after retry" in ln]
        self.assertEqual(len(notes), 1, err.getvalue())
        self.assertIn(f"{REPO}#1", notes[0])
        self.assertIn("(1 of 5)", notes[0])

    def test_two_readers_of_one_short_thread_in_a_tick_print_one_note(self):
        # harmonic-forge#1830 AC4 (pass 1 survivor 1): the queue and the comment
        # watch each reach the same short thread in one tick. Both get None, both
        # re-read, but the note is printed once per tick; the next tick prints again.
        Response = _etag_cache.Response
        state = {"comment_reads": 0}

        def cond(account, path, counter=None):
            if "/comments" in path:
                state["comment_reads"] += 1
                return Response(200, json.dumps([comment(1)]), False)
            return Response(200, json.dumps({"state": "open", "labels": [], "milestone": None,
                                             "comments": 5}), False)
        err, out = io.StringIO(), io.StringIO()
        with mock.patch.object(_etag_cache, "conditional_get", side_effect=cond), \
                contextlib.redirect_stderr(err), contextlib.redirect_stdout(out):
            watch_lane_posts._reset_tick_reads()
            first = watch_lane_posts._fetch_all_comments(REPO, 1)
            second = watch_lane_posts._fetch_all_comments(REPO, 1)
            reads_one_tick = state["comment_reads"]
            watch_lane_posts._end_tick_reads()
            watch_lane_posts._reset_tick_reads()
            third = watch_lane_posts._fetch_all_comments(REPO, 1)
            watch_lane_posts._end_tick_reads()
        self.assertIsNone(first)
        self.assertIsNone(second)
        self.assertIsNone(third)
        self.assertEqual(reads_one_tick, 4, "each reader still reads and retries")
        notes = [ln for ln in err.getvalue().splitlines() if "thread read short after retry" in ln]
        self.assertEqual(len(notes), 2, err.getvalue())
        self.assertEqual(out.getvalue(), "", "two held ticks print no stdout line (harmonic-forge#1831)")

    def test_a_mismatch_the_retry_resolves_is_returned_whole(self):
        # harmonic-forge#1830 AC5: a complete read after the refreshed re-read is
        # returned as before, with no note.
        Response = _etag_cache.Response
        state = {"issue_reads": 0}

        def cond(account, path, counter=None):
            if "/comments" in path:
                return Response(200, json.dumps([comment(1), comment(2)]), False)
            state["issue_reads"] += 1
            count = 3 if state["issue_reads"] == 1 else 2
            return Response(200, json.dumps({"state": "open", "labels": [], "milestone": None,
                                             "comments": count}), False)
        watch_lane_posts._reset_tick_reads()
        err = io.StringIO()
        with mock.patch.object(_etag_cache, "conditional_get", side_effect=cond), \
                contextlib.redirect_stderr(err):
            got = watch_lane_posts._fetch_all_comments(REPO, 1)
        self.assertEqual([c["id"] for c in got], [1, 2])
        self.assertEqual(state["issue_reads"], 2)
        self.assertNotIn("thread read short", err.getvalue())

    # harmonic-forge#1833: a multi-page read is accepted only when a second pass of its
    # pages returns the same comment-id sequence.

    def _shifting(self, count, before, after, *, shift_after, page_status=None):
        """A `conditional_get` whose thread is `before` until `shift_after` comment-page
        reads have been served, then `after`. `page_status(read_no, page)` may return an
        HTTP status to answer a comment-page read with instead."""
        Response = _etag_cache.Response
        state = {"reads": 0}
        self.paths = []

        def pages_of(thread, n):
            return thread[(n - 1) * 100:n * 100]

        def cond(account, path, counter=None):
            self.paths.append(path)
            if "/comments" in path:
                n = int(path.rsplit("page=", 1)[1])
                state["reads"] += 1
                if page_status is not None:
                    status = page_status(state["reads"], n)
                    if status is not None:
                        return Response(status, None, False)
                thread = before if state["reads"] <= shift_after else after
                return Response(200, json.dumps(pages_of(thread, n)), False)
            return Response(200, json.dumps({"state": "open", "labels": [], "milestone": None,
                                             "comments": count}), False)
        return cond

    def _read(self, cond):
        watch_lane_posts._reset_tick_reads()
        err = io.StringIO()
        with mock.patch.object(_etag_cache, "conditional_get", side_effect=cond), \
                contextlib.redirect_stderr(err):
            got = watch_lane_posts._fetch_all_comments(REPO, 1)
        return got, err.getvalue()

    def test_a_page_shift_with_an_equal_length_is_a_failed_read(self):
        """AC1/AC2: c5 is deleted and c102 added after page 1 is read. Pass 1 is
        c1-c100 + [c102]: 101 comments, the count, with c101 missing."""
        before = [comment(i) for i in range(1, 102)]
        after = [comment(i) for i in list(range(1, 5)) + list(range(6, 103))]
        got, err = self._read(self._shifting(101, before, after, shift_after=1))
        self.assertIsNone(got)
        self.assertNotIn((REPO, 1), watch_lane_posts._TICK_THREADS)
        notes = [ln for ln in err.splitlines() if "thread moved during its read" in ln]
        self.assertEqual(len(notes), 1, err)
        self.assertIn(f"{REPO}#1", notes[0])

    def test_an_unchanged_multi_page_thread_is_returned_as_today(self):
        """AC4 second bullet: 201 comments over three static pages."""
        thread = [comment(i) for i in range(1, 202)]
        got, err = self._read(self._shifting(201, thread, thread, shift_after=0))
        self.assertEqual([c["id"] for c in got], list(range(1, 202)))
        pages = [p.rsplit("page=", 1)[1] for p in self.pages_read()]
        self.assertEqual(sorted(pages), ["1", "1", "2", "2", "3", "3"])
        self.assertNotIn("thread moved", err)

    def test_a_comment_posted_between_the_passes_is_held_then_accepted(self):
        """A lane posts c102 after pass 1 of a 101-comment read: pass 2's page 2 is
        [c101, c102]. Held; the next tick reads count 102 and accepts both."""
        before = [comment(i) for i in range(1, 102)]
        after = [comment(i) for i in range(1, 103)]
        got, _err = self._read(self._shifting(101, before, after, shift_after=2))
        self.assertIsNone(got)
        self.assertNotIn((REPO, 1), watch_lane_posts._TICK_THREADS)
        got, err = self._read(self._shifting(102, after, after, shift_after=0))
        ids = [c["id"] for c in got]
        self.assertEqual(ids, list(range(1, 103)))
        self.assertNotIn("thread moved", err)

    def test_a_failed_second_pass_is_a_failed_read(self):
        """Page 2 answers 500 on the second pass only (read 4 of a 101-comment thread)."""
        thread = [comment(i) for i in range(1, 102)]
        cond = self._shifting(101, thread, thread, shift_after=0,
                              page_status=lambda read_no, page: 500 if read_no == 4 else None)
        got, _err = self._read(cond)
        self.assertIsNone(got)
        self.assertNotIn((REPO, 1), watch_lane_posts._TICK_THREADS)

    # harmonic-forge#1831: a thread held short on N=3 consecutive ticks prints one
    # stdout line per hold episode.
    HELD = "operator-owed: belt-thread-held"

    def held_tick(self, mode, out, err, readers=2):
        """One belt tick of `readers` thread reads of REPO#1. `mode` is "short" (1 of 5),
        "complete" (1 of 1) or "http500" (the issue read fails). Returns each read's result."""
        Response = _etag_cache.Response

        def cond(account, path, counter=None):
            if mode == "http500":
                return Response(500, None, False)
            if "/comments" in path:
                return Response(200, json.dumps([comment(1)]), False)
            count = 5 if mode == "short" else 1
            return Response(200, json.dumps({"state": "open", "labels": [], "milestone": None,
                                             "comments": count}), False)
        with mock.patch.object(_etag_cache, "conditional_get", side_effect=cond), \
                contextlib.redirect_stderr(err), contextlib.redirect_stdout(out):
            watch_lane_posts._reset_tick_reads()
            got = [watch_lane_posts._fetch_all_comments(REPO, 1) for _ in range(readers)]
            in_threads = (REPO, 1) in watch_lane_posts._TICK_THREADS
            watch_lane_posts._end_tick_reads()
        if mode == "short":
            # AC3: the 1830 hold is unchanged -- a failed read, never memoized
            self.assertEqual(got, [None] * readers)
            self.assertFalse(in_threads)
        return got

    def held_lines(self, out):
        return [ln for ln in out.getvalue().splitlines() if ln.startswith(self.HELD)]

    def test_three_held_ticks_print_one_stdout_line_and_a_fourth_prints_nothing_more(self):
        out, err = io.StringIO(), io.StringIO()
        for _ in range(2):
            self.held_tick("short", out, err)
        self.assertEqual(self.held_lines(out), [], "two held ticks are under N (kill C: per call)")
        self.held_tick("short", out, err)
        lines = self.held_lines(out)
        self.assertEqual(len(lines), 1, out.getvalue())
        self.assertIn(f"{REPO}#1", lines[0])
        self.assertIn("(1 of 5)", lines[0])
        self.assertIn("3 consecutive ticks", lines[0])
        self.held_tick("short", out, err)
        self.assertEqual(len(self.held_lines(out)), 1, "once per episode, not per tick")
        # AC3: the stderr note is still printed once per held tick
        notes = [ln for ln in err.getvalue().splitlines() if "thread read short after retry" in ln]
        self.assertEqual(len(notes), 4, err.getvalue())

    def test_a_complete_read_ends_the_episode_so_the_next_one_prints_again(self):
        out, err = io.StringIO(), io.StringIO()
        for _ in range(3):
            self.held_tick("short", out, err)
        self.assertEqual(len(self.held_lines(out)), 1)
        got = self.held_tick("complete", out, err)
        self.assertEqual([c["id"] for c in got[0]], [1])
        for _ in range(2):
            self.held_tick("short", out, err)
        self.assertEqual(len(self.held_lines(out)), 1, "the new episode is under N after two ticks")
        self.held_tick("short", out, err)
        self.assertEqual(len(self.held_lines(out)), 2, out.getvalue())

    def test_fewer_than_n_held_ticks_print_nothing(self):
        out, err = io.StringIO(), io.StringIO()
        for _ in range(2):
            self.held_tick("short", out, err)
        self.assertEqual(self.held_lines(out), [])
        self.assertEqual(out.getvalue(), "")

    def test_a_failed_read_neither_resets_nor_advances_the_streak(self):
        out, err = io.StringIO(), io.StringIO()
        self.held_tick("short", out, err)
        self.assertEqual(self.held_tick("http500", out, err), [None, None])
        self.held_tick("short", out, err)
        self.assertEqual(self.held_lines(out), [], "the 500 tick did not advance the streak")
        self.held_tick("short", out, err)
        lines = self.held_lines(out)
        self.assertEqual(len(lines), 1, out.getvalue())
        self.assertIn("3 consecutive ticks", lines[0])

    # harmonic-forge#1831 reforge: the announced set persists per belt in
    # held-<belt_id>.json, so a belt restart neither repeats nor loses the line.

    def held_store(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        return Path(tmp.name) / "held-l2.json"

    def restart(self, path, err=None):
        """A new belt process: the in-memory streak and set are gone; `_main` loads the store."""
        watch_lane_posts._SHORT_STREAK.clear()
        watch_lane_posts._SHORT_ANNOUNCED.clear()
        with contextlib.redirect_stderr(err if err is not None else io.StringIO()):
            watch_lane_posts._load_held_announced(path)

    def test_a_restarted_belt_does_not_announce_an_announced_episode_again(self):
        path = self.held_store()
        out, err = io.StringIO(), io.StringIO()
        self.restart(path)
        for _ in range(3):
            self.held_tick("short", out, err)
        self.assertEqual(len(self.held_lines(out)), 1, out.getvalue())
        self.assertEqual(json.loads(path.read_text()), [f"{REPO}#1"])
        self.restart(path)
        for _ in range(4):
            self.held_tick("short", out, err)
        self.assertEqual(len(self.held_lines(out)), 1, "the restarted belt repeated the line")

    def test_a_complete_read_clears_the_persisted_key_so_a_later_episode_announces(self):
        path = self.held_store()
        out, err = io.StringIO(), io.StringIO()
        self.restart(path)
        self.held_tick("complete", out, err)
        self.assertFalse(path.exists(), "a complete read with nothing announced writes nothing")
        for _ in range(3):
            self.held_tick("short", out, err)
        self.assertEqual(len(self.held_lines(out)), 1)
        self.held_tick("complete", out, err)
        self.assertEqual(json.loads(path.read_text()), [])
        self.restart(path)
        for _ in range(3):
            self.held_tick("short", out, err)
        self.assertEqual(len(self.held_lines(out)), 2, out.getvalue())

    def test_a_corrupt_store_loads_empty_so_the_line_prints(self):
        path = self.held_store()
        path.write_text('["vitalharmony/harmonic-forge#1"', encoding="utf-8")
        out, err, load_err = io.StringIO(), io.StringIO(), io.StringIO()
        self.restart(path, load_err)
        self.assertIn("unreadable", load_err.getvalue())
        for _ in range(3):
            self.held_tick("short", out, err)
        self.assertEqual(len(self.held_lines(out)), 1, out.getvalue())
        self.assertEqual(json.loads(path.read_text()), [f"{REPO}#1"])

    def test_a_store_write_that_raises_still_printed_the_line_first(self):
        path = self.held_store()
        out, err = io.StringIO(), io.StringIO()
        self.restart(path)
        printed_before_write = []

        def failing_replace(src, dst):
            printed_before_write.append(bool(self.held_lines(out)))
            raise OSError("disk full")
        with mock.patch.object(watch_lane_posts.os, "replace", side_effect=failing_replace):
            for _ in range(3):
                self.held_tick("short", out, err)
        self.assertEqual(printed_before_write, [True], "the store was written before the line")
        self.assertEqual(len(self.held_lines(out)), 1, out.getvalue())
        self.assertIn("held-thread store", err.getvalue())
        self.assertFalse(path.exists())

    def test_a_print_that_raises_is_not_announced_so_a_restarted_belt_prints_it(self):
        # #1831 pass 1 survivor: the stdout reader is gone, so the line is not delivered.
        class GoneStdout(io.StringIO):
            def write(self, s):
                raise BrokenPipeError("reader gone")
        path = self.held_store()
        err = io.StringIO()
        self.restart(path)
        for _ in range(3):
            self.held_tick("short", GoneStdout(), err)
        self.assertNotIn((REPO, 1), watch_lane_posts._SHORT_ANNOUNCED)
        self.assertFalse(path.exists(), "an undelivered line was persisted as announced")
        out = io.StringIO()
        self.restart(path)
        for _ in range(3):
            self.held_tick("short", out, err)
        self.assertEqual(len(self.held_lines(out)), 1, out.getvalue())

    def test_a_failed_page_fails_the_whole_read_never_a_short_thread(self):
        Response = _etag_cache.Response

        def cond(account, path, counter=None):
            if "/comments" in path:
                return Response(403, None, False)
            return Response(200, json.dumps({"state": "open", "labels": [], "milestone": None,
                                             "comments": 3}), False)
        watch_lane_posts._reset_tick_reads()
        with mock.patch.object(_etag_cache, "conditional_get", side_effect=cond):
            self.assertIsNone(watch_lane_posts._fetch_all_comments(REPO, 1))

    def test_an_unreadable_issue_means_no_thread_not_an_empty_one(self):
        Response = _etag_cache.Response
        watch_lane_posts._reset_tick_reads()
        with mock.patch.object(_etag_cache, "conditional_get", return_value=Response(502, None, False)):
            self.assertIsNone(watch_lane_posts._fetch_all_comments(REPO, 1))

    # the `since` reader filters the same thread
    def test_since_delivers_new_and_edited_comments_and_drops_old_ones(self):
        thread = [comment(1, updated="2026-11-17T00:00:00Z"),
                  comment(2, updated="2026-11-18T05:00:00Z"),          # edited after since
                  comment(3, updated="2026-11-18T08:00:00Z")]          # new
        with mock.patch.object(watch_lane_posts, "_fetch_all_comments", return_value=thread):
            got = watch_lane_posts._fetch_comments(REPO, 1, "2026-11-18T04:00:00Z")
        self.assertEqual([c["id"] for c in got], [2, 3])

    def test_since_does_not_drop_an_edit_by_filtering_on_created_at(self):
        old_but_edited = {"id": 9, "created_at": "2026-01-01T00:00:00Z", "updated_at": "2026-11-18T07:00:00Z"}
        with mock.patch.object(watch_lane_posts, "_fetch_all_comments", return_value=[old_but_edited]):
            self.assertEqual(len(watch_lane_posts._fetch_comments(REPO, 1, "2026-11-18T00:00:00Z")), 1)

    def test_since_passes_a_failed_thread_read_through_as_none(self):
        with mock.patch.object(watch_lane_posts, "_fetch_all_comments", return_value=None):
            self.assertIsNone(watch_lane_posts._fetch_comments(REPO, 1, "2026-11-18T00:00:00Z"))

    def test_since_outside_a_tick_still_reads_the_whole_thread_never_page_1_only(self):
        watch_lane_posts._end_tick_reads()
        got = self._outside_a_tick_since()
        self.assertEqual([c["id"] for c in got], [101])
        self.assertTrue(any("page=2" in p for p in self.paths))

    def _outside_a_tick_since(self):
        Response = _etag_cache.Response
        self.paths = []
        pages = {1: [comment(i, updated="2026-11-17T00:00:00Z") for i in range(1, 101)],
                 2: [comment(101, updated="2026-11-18T09:00:00Z")]}

        def cond(account, path, counter=None):
            self.paths.append(path)
            if "/comments" in path:
                return Response(200, json.dumps(pages[int(path.rsplit("page=", 1)[1])]), False)
            return Response(200, json.dumps({"state": "open", "labels": [], "milestone": None,
                                             "comments": 101}), False)
        with mock.patch.object(_etag_cache, "conditional_get", side_effect=cond):
            return watch_lane_posts._fetch_comments(REPO, 1, "2026-11-18T00:00:00Z")


class OnTheWireTests(unittest.TestCase):
    """The real cache and `gh_as_raw` against a fake GitHub: a quiet issue costs only 304s."""

    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        patcher = mock.patch.dict(os.environ, {"HOME": tmp.name})
        patcher.start()
        self.addCleanup(patcher.stop)
        _etag_cache._IDENTITY.clear()
        self.addCleanup(_etag_cache._IDENTITY.clear)
        self.addCleanup(watch_lane_posts._end_tick_reads)
        self.gh = FakeGitHub()
        self.gh.logins["vitalharmony"] = "vitalharmony"
        sp = mock.patch("belt_mechanics.subprocess.run", side_effect=self.gh)
        sp.start()
        self.addCleanup(sp.stop)
        meta = {"state": "open", "labels": [], "milestone": None, "comments": 2}
        self.gh.resources[f"repos/{REPO}/issues/1"] = ('W/"i1"', json.dumps(meta))
        self.gh.resources[f"repos/{REPO}/issues/1/comments?per_page=100&page=1"] = (
            'W/"p1"', json.dumps([comment(1), comment(2)]))
        self.before = watch_lane_posts._COUNTER.calls_304

    def tick(self):
        watch_lane_posts._reset_tick_reads()
        return watch_lane_posts._fetch_comments(REPO, 1, "2026-11-18T00:00:00Z")

    def issue_requests(self):
        return [r for r in self.gh.requests if r[1] != "user"]

    def test_an_unchanged_thread_costs_only_conditional_reads_and_no_clock_url(self):
        self.tick()                              # primes the cache
        primed = len(self.issue_requests())
        self.tick()
        second = self.issue_requests()[primed:]
        self.assertEqual(len(second), 2)         # the issue read and one page
        self.assertTrue(all(r[2] for r in second), second)           # every one sent If-None-Match
        self.assertFalse(any("since=" in r[1] for r in self.gh.requests))
        self.assertEqual(watch_lane_posts._COUNTER.calls_304 - self.before, 2)

    def test_the_same_holds_in_the_minutes_after_a_post(self):
        """The old `?since=` URL slid with the clock after any post and could never be conditional."""
        self.tick()
        primed = len(self.issue_requests())
        for _ in range(3):
            self.tick()
        later = self.issue_requests()[primed:]
        self.assertTrue(all(r[2] for r in later))
        self.assertFalse(any("since=" in r[1] for r in self.gh.requests))

    def test_a_new_comment_is_delivered_once_and_the_tick_after_is_all_304s(self):
        self.tick()
        # a third comment lands: the issue count and page 1 both change
        self.gh.resources[f"repos/{REPO}/issues/1"] = (
            'W/"i2"', json.dumps({"state": "open", "labels": [], "milestone": None, "comments": 3}))
        self.gh.resources[f"repos/{REPO}/issues/1/comments?per_page=100&page=1"] = (
            'W/"p2"', json.dumps([comment(1), comment(2), comment(3, updated="2026-11-18T09:00:00Z")]))
        got = self.tick()
        self.assertEqual([c["id"] for c in got], [1, 2, 3])
        primed = len(self.issue_requests())
        self.tick()
        self.assertTrue(all(r[2] for r in self.issue_requests()[primed:]))


if __name__ == "__main__":
    unittest.main()
