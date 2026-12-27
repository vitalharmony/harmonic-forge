"""harmonic-forge#1592 AC3: `issue_thread` reads a whole thread or None, and never raises.

It reads through `gh_read` (harmonic-forge#2166). Here REST comes first and GraphQL never
answers, so a REST failure is a failed read. `test_gh_read.py` covers the choice."""
from __future__ import annotations

import json
import sys
import unittest
from pathlib import Path
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parent))
import issue_thread  # noqa: E402
import _etag_cache  # noqa: E402
import gh_read  # noqa: E402
import manifest_identity  # noqa: E402  (on sys.path via issue_thread)

REPO = "o/r"
URL = f"https://github.com/{REPO}/issues/7"
ISSUE = f"repos/{REPO}/issues/7"
Response = _etag_cache.Response


def page(first: int, n: int) -> Response:
    return Response(200, json.dumps([{"id": i, "body": f"c{i}", "user": {"login": "u"}, "created_at": "t",
                                      "updated_at": "t", "html_url": f"{URL}#issuecomment-{i}"}
                                     for i in range(first, first + n)]), False)


def issue(**changed) -> Response:
    raw = {"number": 7, "title": "t", "state": "open", "state_reason": None, "body": "b", "user": {"login": "u"},
           "labels": [], "milestone": None, "comments": 0, "created_at": "t", "updated_at": "t",
           "closed_at": None, "html_url": URL, **changed}
    return Response(200, json.dumps({k: v for k, v in raw.items() if v != "ABSENT"}), False)


class Reads(unittest.TestCase):
    """GitHub answers by path, as often as it is asked. So a check that is gone gives a
    result, and never a failure that looks like the refusal under test."""

    def setUp(self) -> None:
        self.paths: list[str] = []
        self.served: dict = {}
        patcher = mock.patch.object(_etag_cache, "conditional_get", side_effect=self._get)
        patcher.start()
        self.addCleanup(patcher.stop)
        silent = _etag_cache.RawResponse(None, None, "", "no answer", 1)
        for patcher in (mock.patch.object(manifest_identity, "account_for", return_value="acct"),
                        mock.patch.object(gh_read, "order", return_value=("core", "graphql")),
                        mock.patch.object(_etag_cache, "gh_as_raw", return_value=silent)):
            patcher.start()
            self.addCleanup(patcher.stop)

    def serve(self, *pages, count: int) -> None:
        self.served = {f"{ISSUE}/comments?per_page=100&page={n}": answer for n, answer in enumerate(pages, 1)}
        self.served[ISSUE] = issue(comments=count)
        self.paths.clear()

    def refused(self, reason: str) -> None:
        """No thread, and for `reason`."""
        self.assertIsNone(issue_thread.comments(REPO, 7))
        with self.assertRaisesRegex(Exception, reason):
            gh_read._rest_comments("acct", REPO, 7)

    def _get(self, account: str, path: str, counter=None) -> Response:
        self.assertEqual(account, "acct")
        self.paths.append(path)
        answer = self.served[path]
        if isinstance(answer, Exception):
            raise answer
        return answer


class CommentsTests(Reads):
    def test_full_then_short_page_gives_both_pages(self) -> None:
        self.serve(page(1, 100), page(101, 3), count=103)
        got = issue_thread.comments(REPO, 7)
        self.assertEqual([c["id"] for c in got], list(range(1, 104)))
        pages = [f"{ISSUE}/comments?per_page=100&page={n}" for n in (1, 2)]
        # a second pass, then the issue's own count
        self.assertEqual(self.paths, [*pages, *pages, ISSUE])

    def test_a_count_that_does_not_match_gives_none(self) -> None:
        self.serve(page(1, 100), page(101, 3), count=104)
        self.refused("103 of 104")

    def test_overlapping_pages_are_deduplicated_by_id(self) -> None:
        """A comment deleted between two page reads shifts page 2 back by one."""
        self.serve(page(1, 100), page(100, 4), count=103)
        got = issue_thread.comments(REPO, 7)
        self.assertEqual([c["id"] for c in got], list(range(1, 104)))

    def test_empty_thread_is_an_empty_list_not_none(self) -> None:
        self.serve(page(1, 0), count=0)
        self.assertEqual(issue_thread.comments(REPO, 7), [])

    def test_a_cached_304_page_is_read(self) -> None:
        self.serve(Response(304, page(1, 2).body, True), count=2)
        self.assertEqual(len(issue_thread.comments(REPO, 7)), 2)

    def test_failed_second_page_gives_none(self) -> None:
        # each carries a valid list body, so only the status check rejects it
        for status in (500, 404, 403):
            with self.subTest(status=status):
                self.serve(page(1, 100), Response(status, page(101, 3).body, False), count=103)
                self.refused(f"page=2: HTTP {status}")

    def test_an_exception_gives_none(self) -> None:
        self.serve(page(1, 100), RuntimeError("gh timed out"), count=103)
        self.refused("gh timed out")

    def test_a_304_with_no_cached_body_gives_none(self) -> None:
        self.serve(Response(304, None, False), count=0)
        self.refused("HTTP 304")

    def test_a_non_json_body_gives_none(self) -> None:
        self.serve(Response(200, "<html>", False), count=0)
        self.refused("Expecting value")

    def test_a_non_list_body_gives_none(self) -> None:
        self.serve(Response(200, json.dumps({"message": "x"}), False), count=0)
        self.refused("not a list")

    def test_a_thread_past_the_page_cap_gives_none(self) -> None:
        """Every page to the cap full: the rest is unread, so not a whole thread."""
        cap = gh_read.MAX_PAGES
        self.serve(*[page(100 * n + 1, 100) for n in range(cap)], page(100 * cap + 1, 3), count=100 * cap + 3)
        self.refused(f"more than {cap} pages")

    def test_a_short_last_page_at_the_cap_is_whole(self) -> None:
        total = 100 * (gh_read.MAX_PAGES - 1) + 7
        self.serve(*[page(100 * n + 1, 100) for n in range(gh_read.MAX_PAGES - 1)], page(total - 6, 7), count=total)
        self.assertEqual(len(issue_thread.comments(REPO, 7)), total)


class LabelsTests(Reads):
    def test_label_names(self) -> None:
        self.served = {ISSUE: issue(labels=[{"name": "bug"}, {"name": "tooling"}])}
        self.assertEqual(issue_thread.labels(REPO, 7), {"bug", "tooling"})
        self.assertEqual(self.paths, [ISSUE])

    def test_failures_give_none(self) -> None:
        whole = issue(labels=[{"name": "bug"}]).body
        for answer in (Response(500, None, False), Response(304, None, False), RuntimeError("x"),
                       Response(200, "nope", False), Response(200, "[]", False),
                       issue(labels=[{}]),
                       # a labels-only body is not an issue (no state)
                       issue(state="ABSENT"),
                       # a valid issue body under a failed status
                       Response(403, whole, False)):
            with self.subTest(answer=answer):
                self.served = {ISSUE: answer}
                self.assertIsNone(issue_thread.labels(REPO, 7))


class UnregisteredRepoTests(unittest.TestCase):
    def test_an_unregistered_repo_reads_as_none_without_a_call(self) -> None:
        refusal = manifest_identity.ManifestError("no [[project]] entry for nobody/none")
        with mock.patch.object(manifest_identity, "account_for", side_effect=refusal), \
                mock.patch.object(_etag_cache, "conditional_get") as get:
            self.assertIsNone(issue_thread.comments("nobody/none", 7))
            self.assertIsNone(issue_thread.labels("nobody/none", 7))
        get.assert_not_called()


if __name__ == "__main__":
    unittest.main()
