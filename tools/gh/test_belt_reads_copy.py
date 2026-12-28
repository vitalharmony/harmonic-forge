"""harmonic-forge#2168: the belts read threads through the lanes' shared copy.

GitHub is `test_gh_copy.Case`'s: a map of threads, with the two calls that leave the process
stood in for. `gh_read`, `gh_copy` and the belt's own readers run for real.
"""
import contextlib
import datetime as dt
import fcntl
import io
import json
import os
import re
import sys
import tempfile
import time
import unittest
from pathlib import Path
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parent))
import _etag_cache  # noqa: E402
import belt_mechanics  # noqa: E402
import candidate_store  # noqa: E402
import gh_budget  # noqa: E402
import gh_copy  # noqa: E402
import gh_read  # noqa: E402
import watch_lane_posts as W  # noqa: E402
from test_etag_cache import FakeGitHub  # noqa: E402
from test_gh_copy import REPO, Case  # noqa: E402

NEW = "vitalharmony/hrse"
HANDOFF = "## Handoff\n\n<!-- l1-post v1; kind=handoff; posted-by=LANE1 -->"


class BeltCase(Case):
    def setUp(self):
        super().setUp()
        self.moved: dict = {}  # number -> where that issue is now
        self.skew = 0.0  # seconds added to both clocks
        self.hang = 0.0  # seconds that a GraphQL call takes to give no answer
        self.no_comments = False  # every comments page gives 502
        self.err = io.StringIO()
        for patcher in (mock.patch.object(sys, "stderr", self.err),
                        mock.patch.object(time, "time", lambda real=time.time: real() + self.skew),
                        mock.patch.object(time, "monotonic", lambda real=time.monotonic: real() + self.skew),
                        mock.patch.object(W, "_COUNTER", belt_mechanics.CallCounter())):
            patcher.start()
            self.addCleanup(patcher.stop)
        self.addCleanup(W._end_tick_reads)

    def note(self, line):
        super().note(line)
        W._COUNTER.http_requests += 1

    def rest(self, account, path, counter=None):
        found = re.fullmatch(r"repos/([^/]+/[^/]+)/issues/(\d+)(.*)", path)
        repo, number = found[1], int(found[2])
        if self.no_comments and found[3]:
            return _etag_cache.Response(502, None, False)
        repo = REPO if repo.lower() == REPO.lower() else repo  # GitHub ignores case
        if repo == REPO and number in self.moved:
            repo, number = self.moved[number]
        if repo == REPO:
            return super().rest(account, f"repos/{repo}/issues/{number}{found[3]}", counter)
        self.note(f"rest {repo}#{number}{found[3].split('?')[0]}")
        thread = self.elsewhere[(repo, number)]
        body = json.dumps(thread["comments"] if found[3] else thread["issue"])
        return _etag_cache.Response(200, body, False)

    def query(self, account, argv, **kwargs):
        if self.hang:
            self.note("query hangs")
            self.skew += self.hang
            return _etag_cache.RawResponse(None, None, "", "TimeoutExpired", -1)
        if re.search(r"\bt\d+: issueOrPullRequest", argv[3]):
            return super().query(account, argv, **kwargs)
        self.note("query one")  # the other side of a whole read; REST answers those here
        if self.rest_down:
            raise RuntimeError("no answer")
        payload = {"data": None, "errors": [{"type": "NOT_FOUND", "message": "no such issue"}]}
        return _etag_cache.RawResponse(200, "HTTP/2.0", json.dumps(payload), "", 1)

    def another_lane_reads(self, number):
        gh_copy.thread(REPO, number, 0)

    def ids(self, number):
        found = W._fetch_all_comments(REPO, number)
        return found and [c["id"] for c in found]


class ReplayTests(BeltCase):
    """The lines a belt prints, check by check, from the copy and straight from GitHub's threads."""

    START = 1_800_000_000

    def lines(self, straight):
        """Every line of five checks of three threads, with a change before each check."""
        self.issues.clear()
        for number in (5, 6, 7):
            self.add(number, 2)
        with tempfile.TemporaryDirectory() as tmp:
            marks = belt_mechanics.Watermarks(Path(tmp) / "marks")
            seen, primed, out = belt_mechanics.SeenSet(Path(tmp) / "seen.tsv"), set(), []
            for number, change in enumerate((self.nothing, self.six_posts, self.an_edit, self.a_deletion,
                                             self.nothing)):
                at = time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime(self.START + number * 60))
                change(at)
                W._reset_tick_reads()
                deferred: list = []
                reader = mock.patch.object(gh_read, "thread", self.straight) if straight \
                    else contextlib.nullcontext()
                with reader:
                    lines, failed = W.comment_watch_cycle(
                        [(REPO, n) for n in (5, 6, 7)], {"l1"}, at, marks, seen, primed,
                        deferred_advances=deferred)
                self.assertFalse(failed, self.err.getvalue())
                out.append(lines)
                W.deliver_comment_lines(lines, seen, marks, deferred, out=io.StringIO())
                W._end_tick_reads()
        return out

    def straight(self, repo, number, max_age=None):
        thread = json.loads(json.dumps(self.issues[number]))
        return gh_copy.Answer(thread["issue"], thread["comments"], 0.0, False)

    def post(self, number, cid, at, body=HANDOFF):
        thread = self.issues[number]
        thread["comments"].append(self.comment(number, cid, body, at))
        thread["issue"].update(updated_at=at, comments=len(thread["comments"]))

    def nothing(self, at):
        pass

    def six_posts(self, at):
        for i in range(6):
            self.post(5, 5100 + i, at)
        self.post(7, 7100, at)

    def an_edit(self, at):
        self.issues[6]["comments"][0].update(body=HANDOFF, updated_at=at)
        self.issues[6]["issue"]["updated_at"] = at

    def a_deletion(self, at):
        del self.issues[7]["comments"][0]
        self.issues[7]["issue"].update(updated_at=at, comments=2)
        self.post(7, 7200, at)

    def test_every_line_is_the_same_from_the_copy(self):
        want, got = self.lines(straight=True), self.lines(straight=False)
        self.assertEqual(got, want)
        # not vacuous: six posts and one, the edited comment, the post beside the deletion
        self.assertEqual([len(lines) for lines in want], [0, 7, 1, 1, 0], want)


class AnswerTests(BeltCase):
    def test_an_edit_made_before_the_check_is_seen_by_it(self):
        self.add(5)
        W._reset_tick_reads()
        self.assertEqual(W._fetch_all_comments(REPO, 5)[0]["body"], "hello")
        self.issues[5]["comments"][0].update(body="edited", updated_at="2026-12-02T00:00:00Z")
        self.issues[5]["issue"]["updated_at"] = "2026-12-02T00:00:00Z"
        W._reset_tick_reads()
        self.assertEqual(W._fetch_all_comments(REPO, 5)[0]["body"], "edited")

    def test_what_another_lane_read_during_the_check_costs_no_call(self):
        """`max_age` is how long the check has run, so an answer from inside it is new enough."""
        self.add(5)
        W._reset_tick_reads()
        W._TICK_BEGAN -= 1  # the check has run for a second
        self.another_lane_reads(5)
        self.reads()
        self.assertEqual(W._issue_meta(REPO, 5), ("open", {"a"}, "0.5"))
        self.assertEqual(self.ids(5), [5000])
        self.assertEqual(self.reads(), [])
        self.assertEqual(W._COUNTER.from_copy, 1)

    def test_a_thread_that_cost_a_call_is_not_counted_as_from_the_copy(self):
        self.add(5)
        W._reset_tick_reads()
        self.ids(5)
        self.assertEqual(W._COUNTER.from_copy, 0)

    def test_a_thread_that_neither_the_copy_nor_rest_can_give_is_held_and_not_asked_again(self):
        self.hold(5)
        self.rest_down = True
        self.query_answer = _etag_cache.RawResponse(502, "HTTP/2.0", "", "", 1)
        W._reset_tick_reads()
        self.assertIsNone(self.ids(5))
        self.assertTrue(self.reads())
        self.assertEqual(W._issue_meta(REPO, 5), (None, None, None))
        self.assertTrue(W._issue_is_open(REPO, 5))
        self.assertEqual(self.reads(), [])
        self.assertIn("holding this tick", self.err.getvalue())


class FaultTests(BeltCase):
    """The copy saves calls. When it cannot answer, the thread is read over REST in the same check."""

    def slow_copy(self, seconds):
        """Every answer from the copy takes this long. Returns the numbers that were asked for."""
        asked, real = [], gh_copy.thread

        def slow(repo, number, max_age):
            asked.append(number)
            self.skew += seconds
            return real(repo, number, max_age)
        patcher = mock.patch.object(gh_copy, "thread", slow)
        patcher.start()
        self.addCleanup(patcher.stop)
        return asked

    def test_a_graphql_side_that_hangs_costs_one_wait_and_every_thread_is_read(self):
        numbers = list(range(5, 15))
        self.hold(*numbers)
        self.reads()
        self.hang = 60.0

        def order(account):
            return ("core", "graphql") if gh_budget.unavailable(account, "graphql") else ("graphql", "core")
        with mock.patch.object(gh_read, "order", order):
            for want in (1, 0):  # the next check knows, and does not wait at all
                began = self.skew
                W._reset_tick_reads()
                self.assertEqual([self.ids(n) for n in numbers], [[n * 1000] for n in numbers])
                self.assertEqual(self.reads().count("query hangs"), want)
                self.assertEqual(self.skew - began, 60.0 * want)

    def test_slow_reads_that_succeed_use_up_the_time_for_the_copy(self):
        for number in (5, 6, 7):
            self.add(number)
        asked = self.slow_copy(0.6 * gh_copy.WAIT_SECONDS)
        for _ in range(2):  # the next check asks the copy again
            asked.clear()
            W._reset_tick_reads()
            self.assertEqual([self.ids(n) for n in (5, 6, 7)], [[5000], [6000], [7000]])
            self.assertEqual(asked, [5, 6])

    def test_when_rest_refuses_the_copy_is_asked_though_its_time_is_used_up(self):
        for number in (5, 6, 7):
            self.add(number)
        self.slow_copy(gh_copy.WAIT_SECONDS)
        refused = _etag_cache.Response(403, None, False)

        def graphql(repo, number):  # what the shared reader gives when only GraphQL answers
            return json.loads(json.dumps(self.issues[number]))
        with mock.patch.object(_etag_cache, "conditional_get", return_value=refused), \
                mock.patch.object(gh_read, "issue", lambda *a: graphql(*a)["issue"]), \
                mock.patch.object(gh_read, "comments", lambda *a: graphql(*a)["comments"]):
            W._reset_tick_reads()
            self.assertEqual([self.ids(n) for n in (5, 6, 7)], [[5000], [6000], [7000]])
            self.assertNotIn("holding this tick", self.err.getvalue())
            gh_budget.mark_unavailable("vitalharmony", "graphql", 600)
            W._reset_tick_reads()
            self.assertEqual([self.ids(n) is None for n in (5, 6, 7)], [False, True, True])

    def test_one_quick_failure_does_not_end_the_use_of_the_copy(self):
        for number in (5, 6):
            self.add(number)
        asked, real = [], gh_copy.thread

        def first_fails(repo, number, max_age):
            asked.append(number)
            if number == 5:
                raise gh_read.ReadFailed("HTTP 502")
            return real(repo, number, max_age)
        W._reset_tick_reads()
        with mock.patch.object(gh_copy, "thread", first_fails):
            self.assertEqual([self.ids(n) for n in (5, 6)], [[5000], [6000]])
        self.assertEqual(asked, [5, 6])

    def test_a_fault_of_this_machine_holds_no_thread(self):
        lock = gh_copy.account_dir("vitalharmony") / "store.lock"
        faults = {
            "the lock file cannot be written": contextlib.nullcontext(),
            "the disk is full": mock.patch.object(tempfile, "mkstemp", side_effect=OSError(28, "No space left")),
            "the manifest is broken": mock.patch.object(gh_read, "_account", side_effect=ValueError("line 3"))}
        for number, (name, fault) in enumerate(faults.items(), 5):
            with self.subTest(name):
                self.add(number)
                if number == 5:
                    lock.mkdir()  # `open` fails on it for every user, root too
                W._reset_tick_reads()
                with fault:
                    self.assertEqual(self.ids(number), [number * 1000])
                if number == 5:
                    lock.rmdir()
                self.assertIn(f"#{number}: not from the shared copy", self.err.getvalue())
                self.assertNotIn("holding this tick", self.err.getvalue())

    def test_a_clock_set_back_after_a_post_holds_no_thread(self):
        self.add(5)
        self.another_lane_reads(5)
        gh_copy.posted(REPO, 5, json.dumps(self.comment(5, 5001)))
        self.issues[5]["comments"].append(self.comment(5, 5001))
        self.issues[5]["issue"]["comments"] = 2
        self.skew -= 3600
        for _ in range(2):
            W._reset_tick_reads()
            self.assertEqual(self.ids(5), [5000, 5001])

    def test_a_clock_set_back_makes_no_old_copy_new(self):
        self.add(5)
        self.another_lane_reads(5)
        self.issues[5]["comments"].append(self.comment(5, 5001))
        self.issues[5]["issue"]["comments"] = 2
        self.skew -= 3600
        W._reset_tick_reads()
        self.assertEqual(self.ids(5), [5000, 5001])

    def test_a_rate_limited_graphql_side_is_asked_once(self):
        numbers = list(range(5, 15))
        self.hold(*numbers)
        self.reads()
        self.query_answer = _etag_cache.RawResponse(403, "HTTP/2.0 403", "{}", "secondary rate limit", 1)
        W._reset_tick_reads()
        self.assertEqual([self.ids(n) for n in numbers], [[n * 1000] for n in numbers])
        self.assertEqual(len([r for r in self.reads() if r.startswith("query")]), 1)

    def test_an_answer_from_inside_the_check_does_not_go_stale_while_it_is_handed_over(self):
        self.add(5)
        W._reset_tick_reads()
        self.another_lane_reads(5)
        path = gh_copy.account_dir("vitalharmony") / gh_copy._name(REPO, 5)
        record = json.loads(path.read_text())
        record["asked_at"] -= 1000  # so that the ask is noted, which can wait for a lock
        path.write_text(json.dumps(record))
        W._TICK_BEGAN = record["confirmed_at"] - 0.05
        self.reads()
        real = gh_copy._writing

        def slow(at):
            self.skew += 0.5
            return real(at)
        with mock.patch.object(gh_copy, "_writing", slow):
            self.assertEqual(self.ids(5), [5000])
        self.assertEqual(self.reads(), [])


class WholeThreadTests(BeltCase):
    """harmonic-forge#1830: a list shorter than the issue's own count is not the thread."""

    def test_a_short_thread_is_held_until_it_is_whole(self):
        for in_check in (True, False):
            with self.subTest(in_check=in_check):
                number = 5 if in_check else 6
                self.add(number, comments=2)
                late = self.issues[number]["comments"].pop()
                W._reset_tick_reads()
                if not in_check:
                    W._end_tick_reads()
                self.assertIsNone(self.ids(number))
                self.assertIn(f"1 of 2 comments of https://github.com/{REPO}/issues/{number}", self.err.getvalue())
                self.issues[number]["comments"].append(late)
                if in_check:
                    W._reset_tick_reads()
                self.assertEqual(self.ids(number), [number * 1000, number * 1000 + 1])

    def test_a_short_thread_from_the_live_reader_is_refused(self):
        self.add(5, comments=2)
        self.issues[5]["comments"].pop()
        with self.assertRaisesRegex(gh_read.graphql.Refused, "1 of 2 comments"):
            gh_read.thread(REPO, 5)

    def test_a_comment_posted_between_the_two_reads_is_delivered(self):
        def post():
            self.during = lambda: None
            self.issues[5]["comments"].append(self.comment(5, 5001))
        self.add(5)
        self.during = post
        self.assertEqual([c["id"] for c in W._read_live(REPO, 5).comments], [5000, 5001])


class ClosedTests(BeltCase):
    def queue(self, pairs, store_read_at=None):
        return W.queue_cycle([REPO], "l2", {(REPO, 5): "handoff owes=implement"}, "", candidate_pairs=pairs,
                             store_read_at=store_read_at)[:2]

    def test_a_closed_issue_whose_thread_cannot_be_read_leaves_the_queue(self):
        self.add(5)
        self.issues[5]["issue"].update(state="closed", closed_at="2026-12-02T00:00:00Z")
        self.no_comments = True
        out = io.StringIO()
        for _ in range(3):
            W._reset_tick_reads()
            self.assertFalse(W._issue_is_open(REPO, 5))
            self.assertIsNone(self.ids(5))
            with contextlib.redirect_stdout(out):
                W._announce_held_threads()
        self.assertIn(f"operator-owed: belt-thread-held {REPO}#5", out.getvalue())
        queued, lines = self.queue({(REPO, 5)})
        self.assertEqual(queued, {})
        self.assertIn("left-queue-for-l2", " ".join(lines))

    def test_an_older_open_copy_does_not_replace_a_closed_state_that_rest_gave(self):
        self.hold(5)
        W._reset_tick_reads()
        self.another_lane_reads(5)
        self.issues[5]["issue"].update(state="closed", closed_at="2026-12-02T00:00:00Z")
        self.no_comments = True
        W._TICK_COPY_SECONDS = gh_copy.WAIT_SECONDS  # REST goes first, and the copy is the last resort
        self.assertFalse(W._issue_is_open(REPO, 5))

    def test_a_handoff_posted_after_the_check_began_survives_a_closed_state_read_before_it(self):
        self.hold(5)
        self.issues[5]["issue"].update(milestone=None, state="closed", closed_at="2026-12-02T00:00:00Z",
                                       updated_at="2026-12-02T00:00:00Z")
        store = self.home / "candidates"
        store.mkdir()
        with mock.patch.object(candidate_store, "DEFAULT_CANDIDATES_DIR", store):
            W._reset_tick_reads()
            self.assertFalse(W._issue_is_open(REPO, 5))
            self.issues[5]["issue"].update(state="open", closed_at=None)
            candidate_store.record_candidate(REPO, 5, "handoff", "l1")
            self.skew += 2
            now = dt.datetime.fromtimestamp(time.time(), dt.timezone.utc)
            self.queue(W.read_queue_candidates([REPO], "l2"), now)
            self.assertEqual(set(W.read_queue_candidates([REPO], "l2")), {(REPO, 5)})


class GoneTests(BeltCase):
    def status(self, issue, repo):
        return mock.patch.object(W, "_http_status", side_effect=lambda _repo, path:
                                 issue if "/issues/" in path else repo)

    def test_a_deleted_issue_is_missing_with_and_without_a_stored_copy(self):
        for stored in (True, False):
            with self.subTest(stored=stored):
                if stored:
                    self.hold(5)
                    del self.issues[5]
                number = 5 if stored else 6
                W._reset_tick_reads()
                with self.status(404, 200):
                    self.assertEqual(W._issue_meta(REPO, number), ("missing", None, None))
                    self.assertIsNone(self.ids(number))
                self.assertIn("retiring its candidate", self.err.getvalue())

    def test_not_found_with_an_unreadable_repo_is_a_failed_read(self):
        W._reset_tick_reads()
        with self.status(404, 404):
            self.assertEqual(W._issue_meta(REPO, 5), (None, None, None))

    def test_a_moved_issue_is_read_at_its_new_address_and_not_retired(self):
        self.elsewhere = {(NEW, 9): {
            "issue": {"number": 9, "title": "t", "state": "open", "state_reason": None, "body": "b",
                      "user": {"login": "someone"}, "labels": [], "milestone": None, "comments": 1,
                      "created_at": "2026-12-01T00:00:00Z", "updated_at": "2026-12-01T00:00:00Z",
                      "closed_at": None, "html_url": f"https://github.com/{NEW}/issues/9"},
            "comments": [{**self.comment(9, 77), "html_url": f"https://github.com/{NEW}/issues/9#issuecomment-77"}]}}
        self.moved[5] = (NEW, 9)
        W._reset_tick_reads()
        with self.status(200, 200):
            self.assertEqual(W._issue_meta(REPO, 5), ("open", set(), None))
            self.assertEqual(self.ids(5), [77])
        self.assertNotIn("retiring", self.err.getvalue())

    def test_an_address_in_another_spelling_is_read_like_any_other(self):
        """GitHub ignores case, and gives a pull request's address with `pull`."""
        for kind in ("issues", "pull"):
            with self.subTest(kind):
                self.add(5)
                thread = self.issues[5]
                for item in (thread["issue"], *thread["comments"]):
                    item["html_url"] = item["html_url"].replace(f"{REPO}/issues", f"VitalHarmony/Harmonic-Forge/{kind}")
                read = W._read_live(REPO, 5)
                self.assertEqual((read.state, [c["id"] for c in read.comments]), ("open", [5000]))


class LockTests(BeltCase):
    def test_a_lock_held_for_the_whole_check_is_waited_for_once(self):
        for number in (5, 6, 7):
            self.add(number)
        folder = gh_copy.account_dir("vitalharmony")
        waits = []
        real = gh_copy._refreshing

        def counted(path):
            waits.append(path)
            return real(path)
        W._reset_tick_reads()
        with open(folder / "refresh.lock", "a", encoding="utf-8") as lock, \
                mock.patch.object(gh_copy, "WAIT_SECONDS", 0.2), \
                mock.patch.object(gh_copy, "_refreshing", counted):
            fcntl.flock(lock, fcntl.LOCK_EX)
            self.assertEqual([self.ids(n) for n in (5, 6, 7)], [[5000], [6000], [7000]])  # over REST
            self.assertEqual(len(waits), 1)
            W._reset_tick_reads()  # the next check asks the copy again
            self.assertEqual(self.ids(5), [5000])
            self.assertEqual(len(waits), 2)


class CounterTests(unittest.TestCase):
    """The shared readers pass no counter, so the belt's is the default one."""

    def test_a_call_with_no_counter_is_counted_only_where_a_default_is_set(self):
        with tempfile.TemporaryDirectory() as home, mock.patch.dict(os.environ, {"HOME": home}):
            github = FakeGitHub()
            github.resources["repos/o/r/issues/1"] = ('W/"1"', "{}")
            for counter, want in ((None, 0), (belt_mechanics.CallCounter(), 1)):
                with mock.patch("belt_mechanics.subprocess.run", side_effect=github), \
                        mock.patch.object(_etag_cache, "default_counter", counter):
                    _etag_cache.conditional_get("vitalharmony", "repos/o/r/issues/1")
                self.assertEqual(counter.calls_rest if counter else 0, want)

    def test_each_budget_is_recorded_under_its_own_name(self):
        counter = belt_mechanics.CallCounter()
        for resource, used in (("core", 7), ("graphql", 9), ("search", 11)):
            counter.record_headers("a", f"X-Ratelimit-Used: {used}\nX-Ratelimit-Reset: 5\n"
                                        f"X-Ratelimit-Resource: {resource}\n")
        self.assertEqual((counter.ratelimit, counter.ratelimit_graphql),
                         ({"a": {"used": 7, "reset": 5}}, {"a": {"used": 9, "reset": 5}}))


if __name__ == "__main__":
    unittest.main()
