"""harmonic-forge#2167: one local copy of GitHub threads, shared by every lane.

GitHub is `Case.issues`, a map of threads in REST's shape. The two calls that leave the
process are stood in for: a REST read, and the refresh query. HOME is a scratch folder.
"""
import ast
import contextlib
import io
import json
import multiprocessing
import os
import re
import subprocess
import sys
import tempfile
import threading
import time
import unittest
from pathlib import Path
from unittest import mock

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE))
import _etag_cache
import gh_copy as C
import gh_read as R
import gh_read_graphql as G
from test_gh_call_guard import setUpModule  # noqa: F401

ME, REPO = "vitalharmony", "vitalharmony/harmonic-forge"
T0 = "2026-12-01T00:00:00Z"
FIVE_MINUTES = 300


class Case(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.home = Path(tmp.name)
        self.log = self.home / "reads.log"
        for patcher in (mock.patch.dict(os.environ, {"HOME": tmp.name}),
                        mock.patch.object(_etag_cache, "conditional_get", self.rest),
                        mock.patch.object(_etag_cache, "gh_as_raw", self.query),
                        mock.patch.object(R, "order", return_value=("core", "graphql")),
                        mock.patch.object(R, "_account", return_value=ME)):
            patcher.start()
            self.addCleanup(patcher.stop)
        self.issues: dict = {}
        self.free: set = set()          # REST paths with an answer saved for this lane's token
        self.served: dict = {}          # what each saved path last answered
        self.query_answer = None        # an answer to give in place of the real one
        self.during = lambda: None      # runs while a request is on its way
        self.rest_down = False

    # -------------------------------------------------- GitHub

    def add(self, number, comments=1):
        self.issues[number] = {
            "issue": {"number": number, "title": "t", "state": "open", "state_reason": None, "body": "b",
                      "user": {"login": "someone"}, "labels": [{"name": "a"}],
                      "milestone": {"number": 1, "title": "0.5", "state": "open", "due_on": None},
                      "comments": comments, "created_at": T0, "updated_at": T0, "closed_at": None,
                      "html_url": f"https://github.com/{REPO}/issues/{number}"},
            "comments": [self.comment(number, number * 1000 + i) for i in range(comments)]}

    def comment(self, number, cid, body="hello", at=T0):
        return {"id": cid, "user": {"login": "someone"}, "created_at": at, "updated_at": at, "body": body,
                "html_url": f"https://github.com/{REPO}/issues/{number}#issuecomment-{cid}"}

    def note(self, line):
        with open(self.log, "a", encoding="utf-8") as handle:
            handle.write(line + "\n")

    def reads(self) -> list[str]:
        """Every request so far, and forget them."""
        found = self.log.read_text().split("\n")[:-1] if self.log.exists() else []
        self.log.unlink(missing_ok=True)
        return found

    def rest(self, account, path, counter=None):
        match = re.fullmatch(rf"repos/{re.escape(REPO)}/issues/(\d+)(/comments\?per_page=100&page=(\d+))?", path, re.I)
        thread = None if self.rest_down else self.issues.get(int(match.group(1)))
        page = int(match.group(3) or 1)
        body = None if thread is None else json.dumps(
            thread["comments"][100 * (page - 1):100 * page] if match.group(2) else thread["issue"])
        free = path in self.free and self.served.get(path) == body
        self.note(f"{'free' if free else 'rest'} {path.split('/issues/')[1].split('?')[0]}")
        self.during()
        if thread is None:
            return _etag_cache.Response(502 if self.rest_down else 404, None, False)
        self.served[path] = body
        return _etag_cache.Response(304 if free else 200, body, free)

    def query(self, account, argv, **_):
        text = argv[3]
        numbers = [int(n) for n in re.findall(r"t(\d+): issueOrPullRequest\(number: \d+\)", text)]
        self.note(f"query {' '.join(map(str, numbers))}")
        data, errors = {}, []
        for number in numbers:
            thread = self.issues.get(number)
            if thread is None:
                data[f"t{number}"] = None
                errors.append({"type": "NOT_FOUND", "path": ["r0", f"t{number}"], "message": "no such issue"})
                continue
            issue, comments = thread["issue"], thread["comments"]
            stone = issue["milestone"]
            data[f"t{number}"] = {
                "number": number, "closed": issue["state"] == "closed", "updatedAt": issue["updated_at"],
                "labels": {"nodes": issue["labels"]},
                "milestone": stone and {**stone, "state": stone["state"].upper(), "dueOn": stone["due_on"]},
                "comments": {"totalCount": len(comments), "nodes": [
                    {"databaseId": c["id"], "updatedAt": c["updated_at"]} for c in comments[-100:]]}}
        payload = {"data": {"r0": data}, **({"errors": errors} if errors else {})}
        self.during()
        if self.query_answer is not None:
            return self.query_answer
        return _etag_cache.RawResponse(200, "HTTP/2.0", json.dumps(payload), "", 1 if errors else 0)

    # -------------------------------------------------- the copy

    def get(self, number, max_age=FIVE_MINUTES):
        return C.thread(REPO, number, max_age)

    def path(self, number):
        return C.account_dir(ME) / C._name(REPO, number)

    def age(self, *numbers, seconds=1000):
        """Make the copy older, as if the time had passed."""
        for number in numbers:
            record = json.loads(self.path(number).read_text())
            for key in ("confirmed_at", "written_at", "stale_at"):
                if key in record:
                    record[key] -= seconds
            self.path(number).write_text(json.dumps(record))

    def hold(self, *numbers):
        """Put threads in the copy, then make them too old."""
        for number in numbers:
            self.add(number)
            self.get(number)
        self.age(*numbers)
        self.reads()


class ReadTests(Case):
    def test_a_young_copy_costs_nothing_and_carries_its_age(self):
        self.add(5)
        self.get(5)
        self.age(5, seconds=60)
        self.reads()
        found = self.get(5)
        self.assertEqual(self.reads(), [])
        self.assertAlmostEqual(found.age, 60, delta=5)
        self.assertFalse(found.stale)
        self.assertEqual((found.issue, found.comments), (self.issues[5]["issue"], self.issues[5]["comments"]))

    def test_an_unchanged_thread_costs_one_query(self):
        self.hold(5)
        found = self.get(5)
        self.assertEqual(self.reads(), ["query 5"])
        self.assertFalse(found.stale)
        self.assertLess(found.age, 5)

    def test_a_clock_set_back_during_the_call_makes_no_old_answer_new(self):
        """harmonic-forge#2168: the caller asked at 1010 for nothing from before 1005."""
        record = {"issue": {}, "confirmed_at": 1000}
        with mock.patch.object(time, "time", return_value=1003):
            self.assertFalse(C._fresh(record, 5, 1010))
            self.assertTrue(C._fresh(record, 10, 1010))

    def test_an_answer_is_as_old_as_its_request(self):
        self.hold(5)
        self.during = lambda: time.sleep(0.3)
        self.assertGreaterEqual(self.get(5).age, 0.3)

    def test_three_processes_cause_one_read(self):
        self.add(5)
        self.during = lambda: time.sleep(0.2)
        fork = multiprocessing.get_context("fork")
        start, results = fork.Event(), fork.Queue()

        def work():
            start.wait()
            results.put(self.get(5).stale)
        others = [fork.Process(target=work) for _ in range(3)]
        for process in others:
            process.start()
        start.set()
        self.assertEqual([results.get(timeout=20) for _ in others], [False] * 3)
        for process in others:
            process.join()
        self.assertEqual(self.reads(), ["rest 5", "rest 5/comments"])

    def test_every_change_reaches_the_copy_in_one_refresh(self):
        def new_comment(thread):
            thread["comments"].append(self.comment(5, 5999))
            thread["issue"]["comments"] += 1

        def edited(thread):  # the issue's own update time does not move
            thread["comments"][0].update(body="edited", updated_at="2026-12-02T00:00:00Z")

        def deleted(thread):  # nor here
            thread["comments"].pop()
            thread["issue"]["comments"] -= 1

        def swapped(thread):  # one deleted and one added: the count stays
            thread["comments"][-1] = self.comment(5, 5998)

        def closed(thread):
            thread["issue"]["state"] = "closed"

        def labeled(thread):
            thread["issue"]["labels"] = [{"name": "a"}, {"name": "b"}]

        def moved(thread):
            thread["issue"]["milestone"] = None

        def touched(thread):
            thread["issue"].update(body="new", updated_at="2026-12-02T00:00:00Z")
        for change in (new_comment, edited, deleted, swapped, closed, labeled, moved, touched):
            with self.subTest(change=change.__name__):
                self.add(5, comments=2)
                self.path(5).unlink(missing_ok=True)
                self.get(5)
                self.age(5)
                self.reads()
                change(self.issues[5])
                found = self.get(5)
                self.assertEqual((found.issue, found.comments), (self.issues[5]["issue"], self.issues[5]["comments"]))
                self.assertEqual(self.reads(), ["query 5", "rest 5", "rest 5/comments"])

    def test_an_edit_in_the_same_second_as_the_read_is_seen(self):
        def body(thread):
            thread["issue"]["body"] = "edited in that second"

        def comment(thread):
            thread["comments"][0]["body"] = "edited in that second"
        for change in (body, comment):
            for told in (False, True):
                with self.subTest(change=change.__name__, told=told):
                    self.add(5)
                    now = time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime())
                    where = self.issues[5]["issue"] if change is body else self.issues[5]["comments"][0]
                    where["updated_at"] = now
                    self.path(5).unlink(missing_ok=True)
                    self.get(5)
                    change(self.issues[5])
                    if told:
                        C.mark_stale(REPO, 5)
                    found = self.get(5, max_age=0)
                    self.assertEqual((found.issue, found.comments, found.stale),
                                     (self.issues[5]["issue"], self.issues[5]["comments"], False))

    def test_one_refresh_confirms_every_watched_thread(self):
        self.hold(5, 6, 7)
        self.issues[6]["issue"]["state"] = "closed"
        self.get(7)
        self.assertEqual(self.reads(), ["query 7 5 6", "rest 6", "rest 6/comments"])
        self.assertEqual(self.get(6).issue["state"], "closed")
        self.get(5)
        self.assertEqual(self.reads(), [])

    def test_the_query_asks_every_compared_field_of_each_thread_in_its_own_repo(self):
        fields = ("number closed updatedAt labels(first: 100) { nodes { name } } "
                  "milestone { number title state dueOn } "
                  "comments(last: 100) { totalCount nodes { databaseId updatedAt } }")
        either = (f"t5: issueOrPullRequest(number: 5) {{ ... on Issue {{  {fields} }} "
                  f"... on PullRequest {{ {fields} }} }}")
        answer = _etag_cache.RawResponse(200, "", '{"data": {"r0": {"t5": {"a": 1}}, "r1": {"t5": {"b": 2}}}}', "", 0)
        with mock.patch.object(_etag_cache, "gh_as_raw", return_value=answer) as sent:
            found = C._query(ME, [("o/one", 5), ("o/two", 5)])
        self.assertEqual(sent.call_args.args[1][3], (
            f'query=query {{ r0: repository(owner: "o", name: "one") {{ {either} }} '
            f'r1: repository(owner: "o", name: "two") {{ {either} }} }}'))
        self.assertEqual(found, {("o/one", 5): {"a": 1}, ("o/two", 5): {"b": 2}})

    def test_a_refresh_asks_for_at_most_a_hundred_at_a_time(self):
        self.hold(*range(1, 103))
        self.get(102)
        self.assertEqual([len(line.split()) - 1 for line in self.reads()], [100, 2])

    def test_a_missing_thread_does_not_stop_the_others(self):
        self.hold(*range(1, 101))
        del self.issues[50]
        self.get(1)
        self.assertEqual(self.reads(), ["query " + " ".join(str(n) for n in [1, 10, 100, *(
            n for n in sorted(range(2, 100), key=str) if n not in (1, 10, 100))])])
        self.assertFalse(any(self.get(n).stale for n in range(1, 101) if n != 50))
        self.assertEqual(self.reads(), [])
        lost = self.get(50)
        self.assertEqual((lost.stale, lost.not_found, lost.issue["number"]), (True, True, 50))

    def test_a_thread_that_was_never_there_raises(self):
        with self.assertRaises(G.NotFound):
            self.get(404)

    def test_a_saved_not_found_never_hides_an_outage(self):
        with self.assertRaises(G.NotFound):
            self.get(8)
        self.add(8)  # filed since, in the browser
        self.rest_down = True
        with self.assertRaisesRegex(G.ReadFailed, "502"):
            self.get(8)

    def test_an_old_not_found_beside_an_old_answer_never_hides_an_outage(self):
        self.hold(5)
        thread = self.issues.pop(5)
        self.assertTrue(self.get(5).not_found)
        self.issues[5] = thread
        thread["issue"]["body"] = "it is back"
        self.query_answer = _etag_cache.RawResponse(502, "", "", "down", 1)
        self.rest_down = True
        found = self.get(5)
        self.assertEqual((found.stale, found.not_found), (True, False))
        self.rest_down = False
        found = self.get(5)
        self.assertEqual((found.stale, found.not_found, found.issue["body"]), (False, False, "it is back"))

    def test_a_long_thread_is_read_page_by_page(self):
        self.add(5, comments=120)
        self.get(5)
        self.age(5)
        self.reads()
        self.issues[5]["comments"][3].update(body="edited", updated_at="2026-12-02T00:00:00Z")
        found = self.get(5)
        self.assertEqual(found.comments[3]["body"], "edited")
        self.assertFalse(found.stale)

    def test_a_thread_nobody_asked_for_leaves(self):
        self.hold(5, 6)
        record = json.loads(self.path(6).read_text())
        record["asked_at"] -= C.KEEP_SECONDS + 1
        self.path(6).write_text(json.dumps(record))
        self.get(5)
        self.assertEqual(self.reads(), ["query 5"])
        self.assertFalse(self.path(6).exists())

    def test_an_old_thread_is_kept_when_it_is_the_one_asked_for(self):
        self.hold(5)
        self.age(5, seconds=C.KEEP_SECONDS + 1)
        record = json.loads(self.path(5).read_text())
        record["asked_at"] -= C.KEEP_SECONDS + 1
        self.path(5).write_text(json.dumps(record))
        self.query_answer, self.rest_down = _etag_cache.RawResponse(502, "", "", "down", 1), True
        found = self.get(5)
        self.assertEqual((found.stale, found.issue["body"]), (True, "b"))

    def test_an_answer_in_hand_is_given_when_the_disk_is_full(self):
        self.add(5)
        self.get(5)
        record = json.loads(self.path(5).read_text())
        record["asked_at"] -= C.ASKED_STEP_SECONDS + 1
        self.path(5).write_text(json.dumps(record))
        with mock.patch.object(C.tempfile, "mkstemp", side_effect=OSError("disk full")):
            found = self.get(5)
        self.assertEqual((found.issue["body"], found.stale), ("b", False))

    def test_a_comment_deleted_between_the_two_reads_leaves_a_true_count(self):
        self.add(5, comments=2)

        def delete():
            self.during = lambda: None
            self.issues[5]["comments"].pop()
            self.issues[5]["issue"]["comments"] = 1
        self.during = delete
        found = self.get(5)
        self.assertEqual((found.issue["comments"], len(found.comments), found.stale), (1, 1, False))

    def test_a_thread_that_stays_short_is_read_twice_and_never_given_as_whole(self):
        """GitHub's count and its list can be out of step for a while."""
        self.add(5, comments=2)
        late = self.issues[5]["comments"].pop()
        with self.assertRaisesRegex(R.ReadFailed, "no whole thread"):
            self.get(5)
        self.assertEqual(self.reads(), ["rest 5", "rest 5/comments"] * 2)
        self.issues[5]["comments"].append(late)
        self.assertEqual([c["id"] for c in self.get(5).comments], [5000, 5001])

    def test_a_damaged_copy_is_read_again(self):
        self.hold(5)
        self.path(5).write_text("{")
        self.assertEqual(self.get(5).issue, self.issues[5]["issue"])


class SavedAnswerTests(Case):
    def test_a_read_after_a_failed_query_is_free_when_its_answers_are_saved(self):
        self.add(5)
        self.free = {f"repos/{REPO}/issues/5", f"repos/{REPO}/issues/5/comments?per_page=100&page=1"}
        self.get(5)
        self.age(5)
        self.reads()
        self.query_answer = _etag_cache.RawResponse(502, "", "", "down", 1)
        self.assertFalse(self.get(5).stale)
        self.assertEqual(self.reads(), ["query 5", "free 5", "free 5/comments"])


class FailureTests(Case):
    def cut_off(self, answer):
        self.query_answer, self.rest_down = answer, True

    def test_a_failed_refresh_gives_the_old_answer_marked_stale(self):
        limited = {"data": None, "errors": [{"type": "RATE_LIMITED", "message": "API rate limit exceeded"}]}
        for name, answer in {
                "down": _etag_cache.RawResponse(502, "HTTP/2.0", "", "down", 1),
                "no answer": _etag_cache.RawResponse(None, None, "", "timeout", -1),
                "limited": _etag_cache.RawResponse(200, "HTTP/2.0", json.dumps(limited), "", 1),
                "no data": _etag_cache.RawResponse(200, "HTTP/2.0", '{"data": null}', "", 0),
                "not JSON": _etag_cache.RawResponse(200, "HTTP/2.0", "<html>", "", 0)}.items():
            with self.subTest(name=name):
                self.rest_down, self.query_answer = False, None
                self.path(5).unlink(missing_ok=True)
                self.hold(5)
                self.issues[5]["issue"]["state"] = "closed"
                self.cut_off(answer)
                found = self.get(5)
                self.assertTrue(found.stale)
                self.assertGreater(found.age, 900)
                self.assertEqual(found.issue["state"], "open")

    def test_an_error_beside_the_data_confirms_nothing(self):
        self.hold(5)
        node = {"number": 5, "closed": False, "updatedAt": T0, "labels": {"nodes": [{"name": "a"}]},
                "milestone": {"number": 1, "title": "0.5", "state": "OPEN", "dueOn": None},
                "comments": {"totalCount": 1, "nodes": [{"databaseId": 5000, "updatedAt": T0}]}}
        self.cut_off(_etag_cache.RawResponse(200, "HTTP/2.0", json.dumps(
            {"data": {"r0": {"t5": node}}, "errors": [{"type": "INTERNAL", "message": "x"}]}), "", 1))
        self.assertTrue(self.get(5).stale)

    def test_a_failed_first_read_raises(self):
        self.add(5)
        self.rest_down = True
        with self.assertRaisesRegex(G.ReadFailed, "502"):
            self.get(5)

    def test_a_caller_that_waits_too_long_gets_the_old_answer(self):
        self.hold(5)
        started = time.monotonic()
        with C._refreshing(self.path(5).parent) as held, mock.patch.object(C, "WAIT_SECONDS", 0.1):
            self.assertTrue(held)
            found = self.get(5)
        self.assertLess(time.monotonic() - started, 5)
        self.assertTrue(found.stale)
        self.assertEqual(self.reads(), [])


class WriteTests(Case):
    def test_a_posted_comment_is_in_the_copy_with_no_read(self):
        self.add(5)
        self.get(5)
        self.reads()
        new = self.comment(5, 5999, "posted", "2026-12-02T00:00:00Z")
        self.assertEqual(C.posted(REPO, 5, json.dumps(new)), new["html_url"])
        found = self.get(5)
        self.assertEqual(found.comments[-1], new)
        self.assertEqual(found.issue["comments"], 2)
        self.assertEqual(self.reads(), [])

    def test_a_late_answer_to_a_post_never_replaces_a_later_read(self):
        self.hold(5)
        new = self.comment(5, 5999, "posted")
        self.issues[5]["comments"].append({**new, "body": "edited", "updated_at": "2026-12-03T00:00:00Z"})
        self.get(5)
        C.posted(REPO, 5, json.dumps(new))
        self.assertEqual(self.get(5).comments[-1]["body"], "edited")

    def test_our_own_post_never_hides_an_edit_made_before_it(self):
        self.hold(5)
        new = self.comment(5, 5999, "posted", "2026-12-02T00:05:00Z")
        self.issues[5]["comments"].append(new)
        self.issues[5]["issue"].update(title="new", body="edited, and nobody told the copy", comments=2,
                                       updated_at=new["created_at"])
        C.posted(REPO, 5, json.dumps(new))
        found = self.get(5)
        self.assertEqual((found.issue, found.stale), (self.issues[5]["issue"], False))
        self.assertEqual(self.reads(), ["query 5", "rest 5", "rest 5/comments"])

    def test_a_post_that_prints_only_its_url_marks_the_thread_stale(self):
        self.add(5)
        self.get(5)
        self.assertEqual(C.posted(REPO, 5, "https://x/5#issuecomment-1\n"), "https://x/5#issuecomment-1")
        self.reads()
        self.get(5)
        self.assertEqual(self.reads(), ["query 5"])

    def test_a_stale_mark_is_never_served_as_current(self):
        self.add(5)
        self.get(5)
        C.mark_stale(REPO, 5)
        self.issues[5]["issue"]["state"] = "closed"
        self.assertEqual(self.get(5).issue["state"], "closed")
        C.mark_stale(REPO, 5)
        self.query_answer, self.rest_down = _etag_cache.RawResponse(502, "", "", "down", 1), True
        self.assertTrue(self.get(5).stale)

    def test_a_refresh_never_replaces_a_thread_written_after_it_started(self):
        new = self.comment(5, 5999, "posted", "2026-12-02T00:00:00Z")
        for name, act in {"post": lambda: C.posted(REPO, 5, json.dumps(new)),
                          "close": lambda: C.mark_stale(REPO, 5)}.items():
            for held in (True, False):
                with self.subTest(name=name, held=held):
                    self.during = lambda: None
                    self.path(5).unlink(missing_ok=True)
                    self.hold(5)
                    if not held:
                        self.path(5).unlink()
                    old = json.loads(json.dumps(self.issues[5]))

                    def once(act=act):
                        """Our tool acts while the old answer is on its way, once."""
                        self.during = lambda: None
                        act()
                        self.issues[5]["issue"].update(state="closed", updated_at=new["created_at"], comments=2)
                        self.issues[5]["comments"].append(new)
                    self.during = once
                    found = self.get(5)
                    self.assertTrue(found.stale or found.issue != old["issue"], "the old state read as current")
                    self.assertIn(self.get(5, 0).issue["state"], "closed")
                    self.assertEqual(self.get(5).comments[-1]["id"], new["id"])

    def test_a_comment_posted_during_a_full_read_is_not_lost(self):
        self.hold(5)
        self.issues[5]["issue"]["state"] = "closed"  # so the thread is read in full
        new = self.comment(5, 5999, "posted", "2026-12-02T00:00:00Z")

        def post():
            if self.log.read_text().endswith("rest 5/comments\n"):  # its answer lacks the new comment
                self.during = lambda: None
                self.issues[5]["comments"].append(new)
                C.posted(REPO, 5, json.dumps(new))
        self.during = post
        found = self.get(5)
        self.assertEqual(self.reads(), ["query 5", *["rest 5", "rest 5/comments"] * 2])  # read again
        self.assertEqual((found.comments[-1], found.stale), (new, False))

    def test_a_first_read_overtaken_by_a_write_is_read_again_once(self):
        for writes in (1, 2):
            with self.subTest(writes=writes):
                self.add(5)
                self.path(5).unlink(missing_ok=True)
                self.reads()

                def post(writes=writes):
                    seen = self.log.read_text().count("rest 5/comments")
                    if self.log.read_text().endswith("rest 5/comments\n") and seen <= writes:
                        new = self.comment(5, 5900 + seen)
                        self.issues[5]["comments"].append(new)
                        C.posted(REPO, 5, json.dumps(new))
                self.during = post
                self.assertEqual(self.get(5).stale, writes == 2)  # twice: what it read, marked stale
                self.during = lambda: None
                found = self.get(5)
                self.assertEqual((found.stale, found.comments), (False, self.issues[5]["comments"]))

    def test_a_filed_issue_is_in_the_copy(self):
        raw = {**self.issues.get(8, {}), "number": 8, "title": "t", "state": "open", "state_reason": None,
               "body": None, "user": {"login": "me"}, "labels": [{"name": "b", "id": 1}, {"name": "a"}],
               "milestone": None, "comments": 0, "created_at": T0, "updated_at": T0, "closed_at": None,
               "html_url": f"https://github.com/{REPO}/issues/8"}
        self.assertEqual(C.filed(REPO, json.dumps(raw)), raw["html_url"])
        found = self.get(8)
        self.assertEqual((found.issue["labels"], found.comments), ([{"name": "a"}, {"name": "b"}], []))
        self.assertEqual(self.reads(), [])
        self.assertEqual(C.filed(REPO, "https://x/9\n"), "https://x/9")

        # Its own answer handled late: another process has posted on it, or closed it, since.
        new = self.comment(8, 8001)
        C.posted(REPO, 8, json.dumps(new))
        C.filed(REPO, json.dumps(raw))
        self.assertEqual(self.get(8).comments, [new])
        self.add(8)
        self.path(8).unlink()
        C.mark_stale(REPO, 8)
        C.filed(REPO, json.dumps(raw))
        self.reads()
        self.get(8)
        self.assertEqual(self.reads(), ["rest 8", "rest 8/comments"])

    def test_a_copy_that_cannot_be_written_never_fails_the_post(self):
        with mock.patch.object(C, "_writing", side_effect=OSError("disk full")), \
                contextlib.redirect_stderr(io.StringIO()) as said:
            self.assertEqual(C.posted(REPO, 5, json.dumps(self.comment(5, 1))), self.comment(5, 1)["html_url"])
            C.mark_stale(REPO, 5)
        self.assertIn("disk full", said.getvalue())

    def test_a_test_in_the_real_home_folder_writes_nothing(self):
        with mock.patch.object(C.pwd, "getpwuid", return_value=mock.Mock(pw_dir=str(self.home))):
            C.mark_stale(REPO, 5)
        self.assertFalse(self.path(5).exists())
        C.mark_stale(REPO, 5)
        self.assertTrue(self.path(5).exists())

    def test_two_writers_at_once_lose_nothing(self):
        self.add(5)
        self.get(5)
        writers = [threading.Thread(target=C.posted, args=(REPO, 5, json.dumps(self.comment(5, 6000 + n))))
                   for n in range(20)]
        for writer in writers:
            writer.start()
        for writer in writers:
            writer.join()
        self.assertEqual(len(self.get(5).comments), 21)


class WiredTests(Case):
    """Each tool that posts, files or edits a body keeps the copy current itself."""

    def setUp(self):
        super().setUp()
        self.add(5)
        self.get(5)
        self.reads()
        self.new = self.comment(5, 5999, "posted", "2026-12-02T00:00:00Z")

    def gh(self, *args, **_kwargs):
        """The POST answers with what its `--jq` keeps of the comment, the read-back with its body."""
        self.calls = getattr(self, "calls", 0) + 1
        if self.lost == "timeout":
            raise subprocess.TimeoutExpired("gh", 20)
        if self.lost:
            return subprocess.CompletedProcess([], 1, "", "HTTP 502")
        argv = args[0] if isinstance(args[0], list) else list(args)
        kept = argv[argv.index("--jq") + 1] if "--jq" in argv else C.COMMENT_JQ
        said = json.dumps(self.new) if kept == C.COMMENT_JQ else self.new["html_url"]
        return subprocess.CompletedProcess([], 0, said if self.calls == 1 else self.back, "")

    lost = False

    def in_the_copy(self):
        self.assertEqual(self.get(5).comments[-1], self.new)
        self.assertEqual(self.reads(), [])

    def test_a_post_whose_answer_is_lost_marks_the_thread_stale(self):
        import gh_issue
        import imc_waiver
        import l1_post
        import l2_post
        import post_comment
        self.lost = True
        for name, post in {
                "post_comment": lambda: post_comment.post_comment(REPO, 5, Path("x"), "posted"),
                "l1_post": lambda: l1_post.comment_body(REPO, 5, "posted"),
                "l2_post": lambda: l2_post.post(REPO, 5, "posted"),
                "imc_waiver": lambda: imc_waiver.post_and_confirm(REPO, 5, "posted", self.gh),
                "gh_issue": lambda: gh_issue._post_comment(REPO, "5", "posted")}.items():
            with self.subTest(tool=name):
                self.get(5)
                self.reads()
                with mock.patch.object(post_comment.subprocess, "run", self.gh), \
                        mock.patch.object(l1_post, "run", self.gh), mock.patch.object(l2_post, "_gh_api", self.gh), \
                        mock.patch("gh_issue_common._run", self.gh), \
                        contextlib.suppress(SystemExit), contextlib.redirect_stderr(io.StringIO()):
                    post()
                self.get(5)
                self.assertEqual(self.reads(), ["query 5"])

    def test_a_post_that_times_out_marks_the_thread_stale(self):
        import imc_waiver  # only its callers give a time limit
        self.lost = "timeout"
        with self.assertRaises(subprocess.TimeoutExpired):
            imc_waiver.post_and_confirm(REPO, 5, "posted", self.gh)
        self.get(5)
        self.assertEqual(self.reads(), ["query 5"])

    def test_post_comment(self):
        import post_comment
        self.back = "posted\n"
        with mock.patch.object(post_comment.subprocess, "run", self.gh), \
                mock.patch.object(post_comment.tasklist_owed, "record_post"), \
                contextlib.redirect_stdout(io.StringIO()):
            self.assertEqual(post_comment.post_comment(REPO, 5, Path("x"), "posted"), 0)
        self.in_the_copy()

    def test_l1_post(self):
        import l1_post
        self.back = "posted\n"
        with mock.patch.object(l1_post, "run", self.gh):
            self.assertEqual(l1_post.comment_body(REPO, 5, "posted"), (self.new["html_url"], 5999))
        self.in_the_copy()

    def test_l2_post(self):
        import l2_post
        self.back = json.dumps(self.new)
        with mock.patch.object(l2_post, "_gh_api", self.gh):
            self.assertEqual(l2_post.post(REPO, 5, "posted")["comment_id"], 5999)
        self.in_the_copy()

    def test_a_waiver_a_grant_and_a_preclose_record(self):
        import imc_waiver
        self.back = "posted\n"
        self.assertEqual(imc_waiver.post_and_confirm(REPO, 5, "posted", self.gh), self.new["html_url"])
        self.in_the_copy()

    def test_the_body_tool_marks_the_thread_stale(self):
        import post_lane1_issue
        for code, back in ((0, "new body"), (1, "")):
            with self.subTest(code=code):
                self.get(5)
                self.issues[5]["issue"].update(body=f"new body {code}", updated_at=f"2026-12-0{code + 2}T00:00:00Z")
                answer = subprocess.CompletedProcess([], code, back, "HTTP 502")
                with mock.patch.object(post_lane1_issue, "run", return_value=answer), \
                        contextlib.suppress(SystemExit), contextlib.redirect_stderr(io.StringIO()):
                    post_lane1_issue.edit_issue_body(REPO, 5, Path("x"), "new body")
                self.assertEqual(self.get(5).issue["body"], f"new body {code}")

    #: Writers that need not tell the copy, each with its reason.
    TELLS_NOBODY = {
        ("tools/gh/gh_issue_exceptions.py", "_link_blocker"): "the copy does not hold blocked-by links",
        ("tools/hooks/batch_preflight.py", "merge_command"): "it builds the command and never runs it",
        ("tools/gh/l1_post.py", "_open_pr"): "a pull request it opens is not in the copy yet",
        ("tools/runner/te_run.py", "open_pr"): "a pull request it opens is not in the copy yet"}

    def test_every_tool_that_writes_a_thread_tells_the_copy(self):
        """Every `gh` write to an issue or a pull request under tools/ sits in a function that
        tells the copy. Its limit is `gh_traffic`'s: it does not see a command with a starred
        element, or one built in pieces. What such a writer changes arrives as a browser's
        change does, by the next refresh."""
        sys.path.insert(0, str(HERE.parent / "hooks"))
        import gh_traffic
        silent = set()
        for where, argv in gh_traffic.shapes():
            if not self.writes_a_thread(argv):
                continue
            file, line = where.rsplit(":", 1)
            source = (HERE.parents[1] / file).read_text(encoding="utf-8")
            around = [n for n in ast.walk(ast.parse(source)) if isinstance(n, ast.FunctionDef)
                      and n.lineno <= int(line) <= n.end_lineno]
            inner = max(around, key=lambda n: n.lineno, default=None)
            text = ast.get_source_segment(source, inner) if inner else ""
            if not re.search(r"\bgh_copy\.(posted|filed|mark_stale)\(", text):
                silent.add((file, inner.name if inner else ""))
        self.assertEqual(silent, set(self.TELLS_NOBODY))

    @staticmethod
    def writes_a_thread(argv):
        if argv[0] in ("issue", "pr"):
            # Two words alone are a hook's pattern for a command, not a command.
            return len(argv) > 2 and argv[1] not in ("view", "list", "status", "checks", "diff")
        if not any(re.search(r"^/?repos/[^/]+/[^/]+/(issues|pulls)\b", part) for part in argv):
            return False
        method = re.findall(r"^(?:-X=?|--method[=\n])\n?(\w+)$", "\n".join(argv), re.M)
        return method[-1] != "GET" if method else any(re.match(r"-[fF]|--(raw-)?field|--input", p) for p in argv)

    def test_what_counts_as_a_write(self):
        for argv, expected in (
                (["issue", "comment", "5", "--body-file", "f"], True), (["issue", "edit", "5", "--add-label", "b"], True),
                (["pr", "merge", "9"], True), (["issue", "view", "5"], False),
                (["api", "repos/o/r/issues/5/comments", "-f", "body=x"], True),
                (["api", "-X", "PATCH", "repos/o/r/issues/5"], True), (["api", "repos/o/r/issues/5"], False),
                (["api", "-X", "GET", "repos/o/r/issues", "-f", "state=open"], False),
                (["api", "repos/o/r/issues/5/comments", "--field", "body=x"], True),
                (["api", "repos/o/r/issues/5/comments", "--raw-field=body=x"], True),
                (["api", "repos/o/r/issues/5/comments", "-fbody=x"], True),
                (["api", "--method=PATCH", "repos/o/r/issues/5"], True),
                (["api", "-XPATCH", "repos/o/r/issues/5"], True),
                (["api", "--method=GET", "repos/o/r/issues", "-f", "state=open"], False),
                (["api", "-X", "PATCH", "repos/o/r/milestones/5"], False)):
            with self.subTest(argv=argv):
                self.assertEqual(self.writes_a_thread(argv), expected)

    def test_gh_issue_comment(self):
        import gh_issue
        with mock.patch("gh_issue_common._run", self.gh):
            self.assertEqual(gh_issue._post_comment(REPO, "5", "posted").returncode, 0)
        self.in_the_copy()

    def test_gh_issue_filing(self):
        import gh_issue
        self.new = {**self.issues[5]["issue"], "number": 8, "comments": 0,
                    "html_url": f"https://github.com/{REPO}/issues/8"}
        with mock.patch("gh_issue_common._run", self.gh), contextlib.redirect_stdout(io.StringIO()):
            self.assertEqual(gh_issue.create_issue(REPO, "t", "b", []), self.new["html_url"])
        self.assertEqual(self.get(8).issue["number"], 8)
        self.assertEqual(self.reads(), [])


class PrivacyTests(Case):
    def test_the_folder_is_private(self):
        self.add(5)
        folder = self.home / ".claude" / "state" / "gh_copy" / ME
        folder.mkdir(parents=True, mode=0o755)
        self.get(5)
        self.assertEqual(self.path(5).parent, folder)
        self.assertEqual(folder.stat().st_mode & 0o777, 0o700)
        self.assertEqual(self.path(5).stat().st_mode & 0o777, 0o600)

    def test_a_record_holds_what_github_said_and_times(self):
        self.add(5)
        self.get(5)
        C.mark_stale(REPO, 5)
        self.assertLessEqual(set(json.loads(self.path(5).read_text())),
                             {"issue", "comments", "confirmed_at", "asked_at", "written_at", "stale_at", "not_found"})


class LiveTests(Case):
    #: The only production files that may name the copy or a `max_age`. A gate is never one.
    #: The belt only finds work (harmonic-forge#2168).
    MAY_USE_THE_COPY = {"tools/gh/gh_copy.py", "tools/gh/gh_read.py", "tools/gh/watch_lane_posts.py"}
    MAY_WRITE_IT = {"tools/gh/post_comment.py", "tools/gh/l1_post.py", "tools/gh/l2_post.py", "tools/gh/gh_issue.py",
                    "tools/gh/gh_issue_common.py", "tools/gh/imc_waiver.py", "tools/gh/post_lane1_issue.py"}

    def test_a_caller_that_gives_no_age_never_gets_the_copy(self):
        self.hold(5)
        self.get(5)
        self.reads()
        self.issues[5]["issue"]["state"] = "closed"
        found = R.thread(REPO, 5)
        self.assertEqual(self.reads(), ["rest 5", "rest 5/comments"])
        self.assertEqual((found.issue["state"], found.stale), ("closed", False))
        self.assertEqual(R.thread(REPO, 5, max_age=FIVE_MINUTES).issue["state"], "open")

    def test_no_gate_reads_the_copy(self):
        root = HERE.parents[1]
        listed = subprocess.run(["git", "-C", str(root), "ls-files", "-z"], check=True, capture_output=True,
                                text=True)
        for name in listed.stdout.split("\0")[:-1]:  # every tracked file but prose, the effects table and tests
            path = root / name
            if (path.suffix == ".md" or name == "tools/registry/effects.toml" or path.name.startswith("test_")
                    or name in self.MAY_USE_THE_COPY or not path.is_file()):
                continue
            text = path.read_text(encoding="utf-8", errors="replace")
            with self.subTest(file=name):
                if re.search(r"\bgh_read\b", text):
                    self.assertNotRegex(text, r"\bmax_age\b|--max-age")  # it can only be given by name
                if re.search(r"\bgh_copy\b", text):
                    self.assertIn(name, self.MAY_WRITE_IT)
                    self.assertNotRegex(text, r"\bgh_copy\.(?!posted\b|filed\b|mark_stale\b|COMMENT_JQ\b)"
                                              r"|\bfrom gh_copy\b|\bgh_copy as\b")
        with self.assertRaises(TypeError):
            R.thread(REPO, 5, FIVE_MINUTES)

    def test_the_command_prints_the_age(self):
        self.add(5)
        out, err = io.StringIO(), io.StringIO()
        with contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
            self.assertEqual(R.main(["thread", "--repo", REPO, "5", "--max-age", "60"]), 0)
        self.assertEqual(json.loads(out.getvalue())["issue"]["number"], 5)
        self.assertIn("0 s old", err.getvalue())
        with contextlib.redirect_stdout(io.StringIO()) as out, contextlib.redirect_stderr(io.StringIO()):
            self.assertEqual(R.main(["thread", "--repo", REPO, "404", "--max-age", "60"]), 1)
        self.assertEqual(out.getvalue(), "")


if __name__ == "__main__":
    unittest.main()
