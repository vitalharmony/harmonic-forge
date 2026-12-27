"""harmonic-forge#2166: one reader that picks REST or GraphQL by what is left.

`fixtures/gh_read/both_sides.json` holds GitHub's real answers on both sides for the
same items, scrubbed (text is a hash, people are user1, user2...). It has a thread of
107 comments, one with bots, a merged and an open pull request, and closed issues.
"""
import contextlib
import copy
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

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE))
import _etag_cache  # noqa: E402
import gh_budget  # noqa: E402
import gh_read as R  # noqa: E402
import gh_read_graphql as G  # noqa: E402

ME = "vitalharmony"
REPO = "vitalharmony/harmonic-forge"
BOTH_SIDES = json.loads((HERE / "fixtures" / "gh_read" / "both_sides.json").read_text(encoding="utf-8"))
#: What GitHub answers, with HTTP 200, when a budget or a secondary limit is spent.
LIMITED = {"errors": [{"type": "RATE_LIMITED", "message": "API rate limit exceeded for user ID 1."}]}


def headers(resource: str, remaining: int, limit: int = 5000) -> str:
    return (f"HTTP/2.0 200 OK\nX-Ratelimit-Limit: {limit}\nX-Ratelimit-Remaining: {remaining}\n"
            f"X-Ratelimit-Reset: {int(time.time() + 1800)}\nX-Ratelimit-Resource: {resource}\n")


def answer(payload, status=200, stderr="") -> _etag_cache.RawResponse:
    return _etag_cache.RawResponse(status, "HTTP/2.0", json.dumps(payload), stderr, 0 if status == 200 else 1)


class Case(unittest.TestCase):
    """GitHub is `rest`, a map of paths, and `graphql`, a list of answers. After `serve`, each
    GraphQL answer is given only for the query it was recorded with. Nothing leaves the process."""

    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        for patcher in (mock.patch.dict(os.environ, {"HOME": tmp.name}),
                        mock.patch.object(_etag_cache, "conditional_get", self.get),
                        mock.patch.object(_etag_cache, "gh_as_raw", self.raw),
                        mock.patch.object(R, "_account", return_value=ME)):
            patcher.start()
            self.addCleanup(patcher.stop)
        self.calls: list[str] = []
        self.queries: list[str] = []
        self.rest: dict = {}
        self.graphql: list = []
        self.recorded: list[str] = []

    def get(self, account, path, counter=None):
        self.assertEqual(account, ME)
        self.calls.append("core")
        found = self.rest.get(path, 500)
        if isinstance(found, list) and found and isinstance(found[0], Answers):
            found = found[0].next()
        if isinstance(found, int):
            return _etag_cache.Response(found, None, False)
        return _etag_cache.Response(200, json.dumps(found), False)

    def raw(self, account, argv, **_):
        self.assertEqual((account, argv[:3]), (ME, ["api", "graphql", "-f"]))
        self.calls.append("graphql")
        self.queries.append(argv[3])
        found = self.graphql.pop(0) if self.graphql else answer({}, status=502)
        if self.recorded and argv[3] != self.recorded.pop(0):
            return answer({}, status=400, stderr=f"another query was recorded, not {argv[3]}")
        return found if isinstance(found, _etag_cache.RawResponse) else answer(found)

    def left(self, core: int, graphql: int):
        gh_budget.note(ME, headers("core", core))
        gh_budget.note(ME, headers("graphql", graphql))

    def serve(self, case: dict):
        self.rest, self.graphql = copy.deepcopy(case["rest"]), copy.deepcopy(case["graphql"])
        self.recorded = [f"query={query}" for query in case["queries"]]


class Answers:
    """A path that answers differently each time."""

    def __init__(self, *answers):
        self.answers = list(answers)

    def next(self):
        return self.answers.pop(0)


def recorded(read: str, repo: str = REPO) -> dict:
    return next(case for case in BOTH_SIDES if (case["read"], case["repo"]) == (read, repo))


class Choice(Case):
    def test_the_larger_share_wins_both_ways(self):
        self.serve(recorded("issue"))
        for core, graphql, side in ((1000, 4500, "graphql"), (4500, 1000, "core")):
            with self.subTest(side=side):
                self.calls.clear()
                self.left(core, graphql)
                R.issue(REPO, 2166)
                self.assertEqual(self.calls, [side])

    def test_it_compares_shares_not_counts(self):
        """An account with another limit: 4,000 of 15,000 is less than 2,000 of 5,000."""
        gh_budget.note(ME, headers("core", 4000, limit=15000))
        gh_budget.note(ME, headers("graphql", 2000))
        self.assertEqual(R.order(ME)[0], "graphql")

    def test_an_unknown_figure_or_a_tie_uses_the_side_not_used_last(self):
        self.assertEqual(R.order(ME), ("core", "graphql"))  # nothing is known
        gh_budget.note(ME, headers("core", 4999))
        self.assertEqual(R.order(ME)[0], "graphql")  # GraphQL's figure is unknown
        gh_budget.note(ME, headers("graphql", 4999))
        self.assertEqual(R.order(ME)[0], "core")  # a tie
        gh_budget.note(ME, headers("core", 4999))
        self.assertEqual(R.order(ME)[0], "graphql")  # the same tie, with REST used last


class SameOutput(Case):
    READS = {"issue": R.issue, "comments": R.comments, "threads": R.threads, "pull": R.pull,
             "milestones": R.milestones}

    def test_both_sides_give_the_same_output_for_real_items(self):
        for case in BOTH_SIDES:
            with self.subTest(read=case["read"], repo=case["repo"], args=case["args"]):
                got = {}
                for side in R.SIDES:
                    self.serve(case)
                    self.calls.clear()
                    other = R.SIDES[1 - R.SIDES.index(side)]
                    with mock.patch.object(R, "order", return_value=(side, other)):
                        got[side] = self.READS[case["read"]](case["repo"], *case["args"])
                    self.assertEqual(set(self.calls), {side})
                self.assertEqual(json.dumps(got["core"]), json.dumps(got["graphql"]))

    def test_the_sample_covers_the_hard_cases(self):
        def read(case):
            self.serve(case)
            with mock.patch.object(R, "order", return_value=("graphql", "core")):
                return self.READS[case["read"]](case["repo"], *case["args"])

        self.assertEqual(len(read(recorded("comments", "example/long"))), 107)
        self.assertTrue(any(c["user"]["login"].endswith("[bot]") for c in read(recorded("comments", "example/bots"))))
        pulls = [read(case) for case in BOTH_SIDES if case["read"] == "pull"]
        self.assertEqual({(p["state"], p["merged"]) for p in pulls}, {("closed", True), ("open", False)})
        issues = [read(case) for case in BOTH_SIDES if case["read"] == "issue"]
        self.assertEqual({i["state"] for i in issues}, {"open", "closed"})

    def test_a_deleted_user_and_an_empty_body_read_the_same(self):
        case = copy.deepcopy(recorded("comments"))
        path = next(iter(case["rest"]))
        case["rest"][path][0].update(user=None, body=None)
        case["graphql"][0]["data"]["repository"]["issueOrPullRequest"]["comments"]["nodes"][0].update(
            author=None, body="")
        self.serve(case)
        found = [read(ME, REPO, 2216) for read in (R._rest_comments, G.comments)]
        self.assertEqual(found[0], found[1])
        self.assertEqual((found[0][0]["user"], found[0][0]["body"]), ({"login": "ghost"}, ""))


class Failure(Case):
    def test_a_refusal_is_tried_once_on_the_other_side(self):
        for first in R.SIDES:
            with self.subTest(first=first):
                self.serve(recorded("issue"))
                if first == "core":
                    self.rest = {}
                else:
                    self.graphql = [answer({}, status=None, stderr="gh-shim: refused, GraphQL budget low")]
                self.calls.clear()
                other = R.SIDES[1 - R.SIDES.index(first)]
                with mock.patch.object(R, "order", return_value=(first, other)):
                    self.assertEqual(R.issue(REPO, 2166)["number"], 2166)
                self.assertEqual(self.calls, [first, other])

    def test_both_sides_failing_raises_and_names_both(self):
        for read, args in ((R.issue, [1]), (R.comments, [1]), (R.threads, [[1]]), (R.milestones, []), (R.pull, [1])):
            with self.subTest(read=read.__name__):
                self.calls.clear()
                with self.assertRaisesRegex(R.ReadFailed, "REST.*GraphQL|GraphQL.*REST"):
                    read(REPO, *args)
                self.assertEqual(sorted(self.calls), ["core", "graphql"])

    def test_not_found_is_an_answer_on_both_sides(self):
        self.rest = {f"repos/{REPO}/issues/9": 404}
        self.graphql = [{"data": {"repository": {"issueOrPullRequest": None}},
                         "errors": [{"type": "NOT_FOUND", "message": "Could not resolve"}]}]
        for side in R.SIDES:
            self.calls.clear()
            with mock.patch.object(R, "order", return_value=(side, "none")), self.assertRaises(R.NotFound):
                R.issue(REPO, 9)
            self.assertEqual(self.calls, [side])

    def test_an_answer_with_errors_is_never_used_in_part(self):
        case = recorded("threads")
        partial = {**copy.deepcopy(case["graphql"][0]), "errors": [{"type": "INTERNAL", "message": "x"}]}
        self.graphql = [partial]
        with self.assertRaises(G.Refused):
            G.threads(ME, REPO, [2166, 2216])

    def test_a_thread_that_does_not_match_its_count_is_refused(self):
        case = recorded("comments", "example/long")
        self.serve(case)
        self.graphql[-1]["data"]["repository"]["issueOrPullRequest"]["comments"]["nodes"].pop()
        with self.assertRaisesRegex(G.Refused, "106 of 107"):
            G.comments(ME, "example/long", 1190)
        self.serve(case)
        self.rest["repos/example/long/issues/1190"]["comments"] = 108
        with self.assertRaisesRegex(G.Refused, "107 of 108"):
            R._rest_comments(ME, "example/long", 1190)

    def test_a_rest_thread_that_moves_between_two_passes_is_refused(self):
        """One comment deleted and one added: the count still matches."""
        self.serve(recorded("comments", "example/long"))
        path = "repos/example/long/issues/1190/comments?per_page=100&page=2"
        moved = copy.deepcopy(self.rest[path])
        moved[0]["id"] += 1
        self.rest[path] = [Answers(self.rest[path], moved)]
        with self.assertRaisesRegex(G.Refused, "changed while it was read"):
            R._rest_comments(ME, "example/long", 1190)

    def test_an_edit_between_two_passes_gives_the_new_text(self):
        self.serve(recorded("comments", "example/long"))
        path = "repos/example/long/issues/1190/comments?per_page=100&page=1"
        edited = copy.deepcopy(self.rest[path])
        edited[0]["body"] = "edited"
        self.rest[path] = [Answers(self.rest[path], edited)]
        self.assertEqual(R._rest_comments(ME, "example/long", 1190)[0]["body"], "edited")

    def test_a_long_milestone_list_that_moves_is_refused(self):
        def page(numbers):
            return [{"id": n, "number": n, "title": f"m{n}", "state": "open", "due_on": None} for n in numbers]
        path = f"repos/{REPO}/milestones?state=all&per_page=100&page="
        # Number 1 is deleted between the pages, so 101 moves onto the first one.
        self.rest = {f"{path}1": [Answers(page(range(1, 101)), page(range(2, 102)))],
                     f"{path}2": [Answers(page(range(102, 121)), page(range(102, 121)))]}
        with self.assertRaisesRegex(G.Refused, "changed while it was read"):
            R._rest_milestones(ME, REPO)

    def test_threads_never_pairs_an_old_thread_with_a_new_time(self):
        """A comment is replaced between the two reads: the count matches, and the time is the old one."""
        self.serve(recorded("threads"))
        issue = f"repos/{REPO}/issues/2216"
        thread = f"{issue}/comments?per_page=100&page=1"
        old_issue, old_thread = self.rest[issue], self.rest[thread]
        new_issue, new_thread = {**old_issue, "updated_at": "2030-01-01T00:00:00Z"}, copy.deepcopy(old_thread)
        new_thread[0]["id"] += 1
        seen = []

        def get(account, path, counter=None):
            seen.append(path)
            before = len(seen) == 1
            return _etag_cache.Response(200, json.dumps(
                {issue: old_issue if before else new_issue, thread: old_thread if before else new_thread}[path]), False)

        with mock.patch.object(_etag_cache, "conditional_get", get):
            found = R._rest_threads(ME, REPO, [2216])[2216]
        self.assertEqual(found["updated_at"], old_issue["updated_at"])
        self.assertEqual(found["thread"][0]["id"], new_thread[0]["id"])

    def test_a_moved_issue_is_left_to_graphql(self):
        """REST answers for an issue that now lives in another repo, under another number."""
        there = "https://github.com/example/other/issues/5"
        moved = {**recorded("issue")["rest"][f"repos/{REPO}/issues/2166"], "html_url": there}
        # The recorded thread is issue 2216's: the same repo, and another number than 2166.
        same_repo = next(iter(recorded("comments")["rest"].values()))
        thread = [{**raw, "html_url": f"{there}#issuecomment-1"} for raw in same_repo]
        for name, read, comments in (("issue", R._rest_issue, None), ("thread", R._rest_comments, thread),
                                     ("same repo", R._rest_comments, same_repo), ("empty", R._rest_comments, [])):
            with self.subTest(name):
                self.rest = {f"repos/{REPO}/issues/2166": moved,
                             f"repos/{REPO}/issues/2166/comments?per_page=100&page=1": comments}
                with self.assertRaisesRegex(G.Refused, "REST answered with"):
                    read(ME, REPO, 2166)
        self.serve(recorded("issue"))
        for url in (there, f"https://github.com/{REPO}/issues/21660", f"https://github.com/{REPO}/issues/5"):
            with self.subTest(url):
                self.serve(recorded("issue"))
                self.rest[f"repos/{REPO}/issues/2166"]["html_url"] = url
                self.calls.clear()
                with mock.patch.object(R, "order", return_value=("core", "graphql")):
                    self.assertTrue(R.issue(REPO, 2166)["html_url"].endswith("harmonic-forge/issues/2166"))
                self.assertEqual(self.calls, ["core", "graphql"])

    def test_a_repo_name_in_another_case_is_the_same_repo(self):
        path = f"repos/{REPO}/issues/2166"
        self.rest = {path.replace(REPO, REPO.upper()): recorded("issue")["rest"][path]}
        self.assertEqual(R._rest_issue(ME, REPO.upper(), 2166)["number"], 2166)

    def test_an_empty_thread_is_an_empty_list(self):
        issue = f"repos/{REPO}/issues/2166"
        self.rest = {issue: {**recorded("issue")["rest"][issue], "comments": 0},
                     f"{issue}/comments?per_page=100&page=1": []}
        self.assertEqual(R._rest_comments(ME, REPO, 2166), [])

    def test_a_graphql_milestone_list_that_is_not_whole_is_refused(self):
        self.serve(recorded("milestones"))
        self.assertEqual(len(G.milestones(ME, REPO)), 10)
        self.serve(recorded("milestones"))
        self.graphql[0]["data"]["repository"]["milestones"]["nodes"].pop()
        with self.assertRaisesRegex(G.Refused, "9 of 10"):
            G.milestones(ME, REPO)

    def test_threads_refuses_a_wrong_count_on_both_sides(self):
        self.serve(recorded("threads"))
        self.rest[f"repos/{REPO}/issues/2216"]["comments"] += 1
        self.graphql[0]["data"]["repository"]["t2216"]["comments"]["totalCount"] += 1
        for read in (R._rest_threads, G.threads):
            with self.subTest(read.__module__), self.assertRaisesRegex(G.Refused, "10 of 11"):
                read(ME, REPO, [2166, 2216])

    def test_every_rest_refusal_status_reaches_graphql(self):
        for status in (401, 403, 429, 500, 502):
            with self.subTest(status):
                self.serve(recorded("issue"))
                self.rest = {f"repos/{REPO}/issues/2166": status}
                with mock.patch.object(R, "order", return_value=("core", "graphql")):
                    self.assertEqual(R.issue(REPO, 2166)["number"], 2166)

    def test_a_mixed_error_list_is_not_a_not_found(self):
        self.serve(recorded("issue"))
        self.graphql = [{"data": None, "errors": [{"type": "NOT_FOUND", "message": "x"},
                                                  {"type": "FORBIDDEN", "message": "y"}]}]
        self.calls.clear()
        with mock.patch.object(R, "order", return_value=("graphql", "core")):
            self.assertEqual(R.issue(REPO, 2166)["number"], 2166)
        self.assertEqual(self.calls, ["graphql", "core"])

    def test_the_command_prints_no_json_for_a_failure(self):
        out, err = io.StringIO(), io.StringIO()
        with contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
            self.assertEqual(R.main(["comments", "--repo", REPO, "1"]), 1)
        self.assertEqual(out.getvalue(), "")
        self.assertIn("gh-read: failed", err.getvalue())
        self.serve(recorded("issue"))
        with contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
            self.assertEqual(R.main(["issue", "--repo", REPO, "2166"]), 0)
        self.assertEqual(json.loads(out.getvalue())["number"], 2166)
        self.assertRegex(err.getvalue(), r"gh-read: (REST|GraphQL)\n$")


class HiddenLimit(Case):
    """A refusal while the headers still show a full budget."""

    def refusals(self):
        return (("an HTTP 200 with a rate-limit error", answer(LIMITED)),
                ("a secondary limit", answer({"message": "You have exceeded a secondary rate limit."}, status=403)),
                ("too many requests", answer({"message": "API rate limit exceeded"}, status=429)))

    def test_it_sends_reads_to_rest_for_ten_minutes(self):
        for name, refusal in self.refusals():
            with self.subTest(name):
                gh_budget.record_path(ME).unlink(missing_ok=True)
                self.left(1000, 4900)
                self.serve(recorded("issue"))
                self.graphql = [refusal]
                self.calls.clear()
                self.assertEqual(R.issue(REPO, 2166)["number"], 2166)
                self.assertEqual(self.calls, ["graphql", "core"])
                self.left(1000, 4900)  # a later good header does not clear it
                self.calls.clear()
                R.issue(REPO, 2166)
                self.assertEqual(self.calls, ["core"])
                now = time.time()
                for later, side in ((590, "core"), (610, "graphql")):
                    with mock.patch.object(gh_budget.time, "time", return_value=now + later):
                        self.assertEqual(R.order(ME)[0], side, later)

    def test_a_repo_named_after_a_rate_limit_is_only_not_found(self):
        missing = {"type": "NOT_FOUND", "message": "Could not resolve to a Repository named 'example/rate-limit'."}
        self.graphql = [{"data": None, "errors": [missing]}]
        with self.assertRaises(R.NotFound):
            G.issue(ME, "example/rate-limit", 1)
        self.assertFalse(gh_budget.unavailable(ME, "graphql"))
        self.graphql = [{"data": None, "errors": [missing, *LIMITED["errors"]]}]
        with self.assertRaisesRegex(G.Refused, "rate limited"):
            G.issue(ME, "example/rate-limit", 1)
        self.assertTrue(gh_budget.unavailable(ME, "graphql"))

    def test_a_call_that_gets_no_answer_sends_the_next_reads_to_rest(self):
        """harmonic-forge#2168: else every read waits for the same timeout again."""
        self.left(1000, 4900)
        self.serve(recorded("issue"))
        self.graphql = [_etag_cache.RawResponse(None, None, "", "TimeoutExpired", -1)]
        for want in (["graphql", "core"], ["core"]):
            self.calls.clear()
            self.assertEqual(R.issue(REPO, 2166)["number"], 2166)
            self.assertEqual(self.calls, want)

    def test_an_ordinary_refusal_does_not_mark_graphql(self):
        self.left(1000, 4900)
        self.serve(recorded("issue"))
        self.graphql = [answer({}, status=502)]
        R.issue(REPO, 2166)
        self.assertEqual(R.order(ME)[0], "graphql")

    def test_a_mark_from_a_clock_that_moved_back_is_ignored(self):
        gh_budget.mark_unavailable(ME, "graphql", 10 * 3600)
        self.assertFalse(gh_budget.unavailable(ME, "graphql"))


class Queries(Case):
    def test_no_query_searches_and_every_issue_is_named(self):
        for case in BOTH_SIDES:
            self.serve(case)
            with mock.patch.object(R, "order", return_value=("graphql", "core")):
                SameOutput.READS[case["read"]](case["repo"], *case["args"])
        self.assertGreater(len(self.queries), 10)
        for text in self.queries:
            self.assertNotRegex(text, r"search\s*\(")
            self.assertNotRegex(text, r"\bissues\s*\(|\bpullRequests\s*\(|\bissueComments\s*\(")
            self.assertNotIn("mutation", text)

    def test_threads_is_one_query_for_many_issues(self):
        self.serve(recorded("threads"))
        G.threads(ME, REPO, [2166, 2216])
        self.assertEqual(len(self.queries), 1)
        self.assertEqual(re.findall(r"t(\d+): issueOrPullRequest\(number: (\d+)\)", self.queries[0]),
                         [("2166", "2166"), ("2216", "2216")])

    def test_a_repo_name_cannot_change_the_query(self):
        with self.assertRaises(ValueError):
            G.issue(ME, 'o/r") { id } x: repository(owner: "o', 1)
        self.assertEqual(self.queries, [])

    def test_the_number_of_threads_is_bounded(self):
        for numbers in ([], list(range(1, 102))):
            with self.assertRaises(ValueError):
                R.threads(REPO, numbers)
        self.assertEqual(self.calls, [])


if __name__ == "__main__":
    unittest.main()
