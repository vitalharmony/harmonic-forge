"""harmonic-forge#1592 AC3: `issue_thread` reads a whole thread or None, and never raises."""
from __future__ import annotations

import json
import sys
import unittest
from pathlib import Path
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parent))
import issue_thread  # noqa: E402
import _etag_cache  # noqa: E402
import manifest_identity  # noqa: E402  (on sys.path via issue_thread)

REPO = "o/r"
Response = _etag_cache.Response


def page(first: int, n: int) -> Response:
    return Response(200, json.dumps([{"id": i, "body": f"c{i}"} for i in range(first, first + n)]), False)


class Reads(unittest.TestCase):
    def setUp(self) -> None:
        self.paths: list[str] = []
        self.answers: list = []
        patcher = mock.patch.object(_etag_cache, "conditional_get", side_effect=self._get)
        patcher.start()
        self.addCleanup(patcher.stop)
        patcher = mock.patch.object(manifest_identity, "account_for", return_value="acct")
        patcher.start()
        self.addCleanup(patcher.stop)

    def _get(self, account: str, path: str, counter=None) -> Response:
        self.assertEqual(account, "acct")
        self.paths.append(path)
        answer = self.answers.pop(0)
        if isinstance(answer, Exception):
            raise answer
        return answer


class CommentsTests(Reads):
    def test_full_then_short_page_gives_both_pages(self) -> None:
        self.answers = [page(1, 100), page(101, 3)]
        got = issue_thread.comments(REPO, 7)
        self.assertEqual([c["id"] for c in got], list(range(1, 104)))
        self.assertEqual(self.paths, [f"repos/{REPO}/issues/7/comments?per_page=100&page=1",
                                      f"repos/{REPO}/issues/7/comments?per_page=100&page=2"])

    def test_overlapping_pages_are_deduplicated_by_id(self) -> None:
        """A comment deleted between two page reads shifts page 2 back by one."""
        self.answers = [page(1, 100), page(100, 4)]
        got = issue_thread.comments(REPO, 7)
        self.assertEqual([c["id"] for c in got], list(range(1, 104)))

    def test_empty_thread_is_an_empty_list_not_none(self) -> None:
        self.answers = [Response(200, "[]", False)]
        self.assertEqual(issue_thread.comments(REPO, 7), [])

    def test_a_cached_304_page_is_read(self) -> None:
        self.answers = [Response(304, page(1, 2).body, True)]
        self.assertEqual(len(issue_thread.comments(REPO, 7)), 2)

    def test_failed_second_page_gives_none(self) -> None:
        # the 403 carries a valid list body, so only the status check rejects it
        for failed in (Response(500, None, False), Response(404, "{}", False),
                       Response(403, page(101, 3).body, False)):
            with self.subTest(status=failed.status):
                self.answers = [page(1, 100), failed]
                self.assertIsNone(issue_thread.comments(REPO, 7))

    def test_an_exception_gives_none(self) -> None:
        self.answers = [page(1, 100), RuntimeError("gh timed out")]
        self.assertIsNone(issue_thread.comments(REPO, 7))

    def test_a_304_with_no_cached_body_gives_none(self) -> None:
        self.answers = [Response(304, None, False)]
        self.assertIsNone(issue_thread.comments(REPO, 7))

    def test_a_non_json_body_gives_none(self) -> None:
        self.answers = [Response(200, "<html>", False)]
        self.assertIsNone(issue_thread.comments(REPO, 7))

    def test_a_non_list_body_gives_none(self) -> None:
        self.answers = [Response(200, json.dumps({"message": "x"}), False)]
        self.assertIsNone(issue_thread.comments(REPO, 7))

    def test_a_thread_past_the_page_cap_gives_none(self) -> None:
        """Every page to the cap full: the rest is unread, so not a whole thread."""
        self.answers = [page(100 * n + 1, 100) for n in range(issue_thread._MAX_PAGES)]
        self.assertIsNone(issue_thread.comments(REPO, 7))
        self.assertEqual(self.answers, [])

    def test_a_short_last_page_at_the_cap_is_whole(self) -> None:
        self.answers = [page(100 * n + 1, 100) for n in range(issue_thread._MAX_PAGES - 1)]
        self.answers.append(page(100 * (issue_thread._MAX_PAGES - 1) + 1, 7))
        self.assertEqual(len(issue_thread.comments(REPO, 7)), 100 * (issue_thread._MAX_PAGES - 1) + 7)


class LabelsTests(Reads):
    def test_label_names(self) -> None:
        self.answers = [Response(200, json.dumps({"state": "open",
                                                  "labels": [{"name": "bug"}, {"name": "tooling"}]}), False)]
        self.assertEqual(issue_thread.labels(REPO, 7), {"bug", "tooling"})
        self.assertEqual(self.paths, [f"repos/{REPO}/issues/7"])

    def test_failures_give_none(self) -> None:
        issue = json.dumps({"state": "open", "labels": [{"name": "bug"}]})
        for answer in (Response(500, None, False), Response(304, None, False), RuntimeError("x"),
                       Response(200, "nope", False), Response(200, "[]", False),
                       Response(200, json.dumps({"state": "open", "labels": [{}]}), False),
                       # a labels-only body is not an issue (no state)
                       Response(200, json.dumps({"labels": []}), False),
                       # a valid issue body under a failed status
                       Response(403, issue, False)):
            with self.subTest(answer=answer):
                self.answers = [answer]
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
