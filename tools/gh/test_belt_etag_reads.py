"""The belt's thread reads: what a thread that cannot be read holds and says
(harmonic-forge#1830, #1831), and what `_fetch_comments` keeps of a thread (harmonic-forge#1393).
How a thread is read is `gh_read`'s; `test_belt_reads_copy.py` runs both together.
"""
import contextlib
import io
import json
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parent))
import gh_copy  # noqa: E402
import gh_read  # noqa: E402
import watch_lane_posts  # noqa: E402

REPO = "vitalharmony/harmonic-forge"


def comment(i, updated="2026-11-18T00:00:00Z"):
    return {"id": i, "body": f"c{i}", "created_at": "2026-11-17T00:00:00Z", "updated_at": updated}


def answer(comments):
    return gh_copy.Answer({"state": "open", "labels": [], "milestone": None}, comments, 0.0, False)


class HeldThreadTests(unittest.TestCase):
    """`_fetch_all_comments` and the end of a tick, against a faked `gh_read.thread`."""

    def setUp(self):
        self.addCleanup(watch_lane_posts._end_tick_reads)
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
    # harmonic-forge#1831: a thread that could not be read on N=3 ticks in a row prints one
    # stdout line per hold episode.
    HELD = "operator-owed: belt-thread-held"

    def held_tick(self, mode, out, err, others=None):
        """One belt tick that reads REPO#1 twice. `mode` is "failed" or "complete". `others`
        maps another thread, `(repo, number)`, to its mode."""
        modes = {(REPO, 1): mode, **(others or {})}

        def thread(repo, number, max_age=None):
            if modes[(repo, number)] == "failed":
                raise gh_read.ReadFailed("1 of 5 comments")
            return answer([comment(1)])
        with mock.patch.object(gh_read, "thread", side_effect=thread), \
                mock.patch.object(watch_lane_posts._etag_cache, "conditional_get",
                                  side_effect=RuntimeError("HTTP 502")), \
                contextlib.redirect_stderr(err), contextlib.redirect_stdout(out):
            watch_lane_posts._reset_tick_reads()
            got = [watch_lane_posts._fetch_all_comments(REPO, 1) for _ in range(2)]
            for key in others or {}:
                watch_lane_posts._issue_meta(*key)
            watch_lane_posts._announce_held_threads()
            watch_lane_posts._end_tick_reads()
        if mode == "failed":
            self.assertEqual(got, [None, None])
        return got

    def held_lines(self, out):
        return [ln for ln in out.getvalue().splitlines() if ln.startswith(self.HELD)]

    def test_three_held_ticks_print_one_stdout_line_and_a_fourth_prints_nothing_more(self):
        out, err = io.StringIO(), io.StringIO()
        for _ in range(2):
            self.held_tick("failed", out, err)
        self.assertEqual(self.held_lines(out), [], "two held ticks are under N (kill C: per call)")
        self.held_tick("failed", out, err)
        lines = self.held_lines(out)
        self.assertEqual(len(lines), 1, out.getvalue())
        self.assertIn(f"{REPO}#1", lines[0])
        self.assertIn("3 consecutive ticks", lines[0])
        self.held_tick("failed", out, err)
        self.assertEqual(len(self.held_lines(out)), 1, "once per episode, not per tick")
        # the stderr note is printed once per held tick, whoever asks (harmonic-forge#1830 AC4)
        notes = [ln for ln in err.getvalue().splitlines() if "thread read failed" in ln]
        self.assertEqual(len(notes), 4, err.getvalue())
        self.assertIn(f"{REPO}#1", notes[0])
        self.assertIn("HTTP 502", notes[0])

    def test_a_complete_read_ends_the_episode_so_the_next_one_prints_again(self):
        out, err = io.StringIO(), io.StringIO()
        for _ in range(3):
            self.held_tick("failed", out, err)
        self.assertEqual(len(self.held_lines(out)), 1)
        got = self.held_tick("complete", out, err)
        self.assertEqual([c["id"] for c in got[0]], [1])
        for _ in range(2):
            self.held_tick("failed", out, err)
        self.assertEqual(len(self.held_lines(out)), 1, "the new episode is under N after two ticks")
        self.held_tick("failed", out, err)
        self.assertEqual(len(self.held_lines(out)), 2, out.getvalue())

    def test_fewer_than_n_held_ticks_print_nothing(self):
        out, err = io.StringIO(), io.StringIO()
        for _ in range(2):
            self.held_tick("failed", out, err)
        self.assertEqual(self.held_lines(out), [])
        self.assertEqual(out.getvalue(), "")

    def test_an_outage_of_the_whole_account_prints_no_line_and_breaks_the_row(self):
        """harmonic-forge#2168: a tick counts when another thread of the same account was read."""
        out, err = io.StringIO(), io.StringIO()
        other, elsewhere = (REPO, 2), ("kenekted/kenekted-platform", 3)
        for _ in range(4):
            self.held_tick("failed", out, err, {other: "failed", elsewhere: "complete"})
        self.assertEqual(self.held_lines(out), [])
        for _ in range(2):
            self.held_tick("failed", out, err, {other: "complete"})
        self.held_tick("failed", out, err, {other: "failed"})
        for _ in range(2):
            self.held_tick("failed", out, err, {other: "complete"})
        self.assertEqual(self.held_lines(out), [])
        self.held_tick("failed", out, err, {other: "complete"})
        self.assertEqual(len(self.held_lines(out)), 1, out.getvalue())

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
            self.held_tick("failed", out, err)
        self.assertEqual(len(self.held_lines(out)), 1, out.getvalue())
        self.assertEqual(json.loads(path.read_text()), [f"{REPO}#1"])
        self.restart(path)
        for _ in range(4):
            self.held_tick("failed", out, err)
        self.assertEqual(len(self.held_lines(out)), 1, "the restarted belt repeated the line")

    def test_a_complete_read_clears_the_persisted_key_so_a_later_episode_announces(self):
        path = self.held_store()
        out, err = io.StringIO(), io.StringIO()
        self.restart(path)
        self.held_tick("complete", out, err)
        self.assertFalse(path.exists(), "a complete read with nothing announced writes nothing")
        for _ in range(3):
            self.held_tick("failed", out, err)
        self.assertEqual(len(self.held_lines(out)), 1)
        self.held_tick("complete", out, err)
        self.assertEqual(json.loads(path.read_text()), [])
        self.restart(path)
        for _ in range(3):
            self.held_tick("failed", out, err)
        self.assertEqual(len(self.held_lines(out)), 2, out.getvalue())

    def test_a_corrupt_store_loads_empty_so_the_line_prints(self):
        path = self.held_store()
        path.write_text('["vitalharmony/harmonic-forge#1"', encoding="utf-8")
        out, err, load_err = io.StringIO(), io.StringIO(), io.StringIO()
        self.restart(path, load_err)
        self.assertIn("unreadable", load_err.getvalue())
        for _ in range(3):
            self.held_tick("failed", out, err)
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
                self.held_tick("failed", out, err)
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
            self.held_tick("failed", GoneStdout(), err)
        self.assertNotIn((REPO, 1), watch_lane_posts._SHORT_ANNOUNCED)
        self.assertFalse(path.exists(), "an undelivered line was persisted as announced")
        out = io.StringIO()
        self.restart(path)
        for _ in range(3):
            self.held_tick("failed", out, err)
        self.assertEqual(len(self.held_lines(out)), 1, out.getvalue())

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


if __name__ == "__main__":
    unittest.main()
