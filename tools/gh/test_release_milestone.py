"""harmonic-forge#1382 cluster verdict C1: one definition of the current
release. R-0404 (`l1_post.current_release_milestone`), the parking test in
`gh_issue` and the belt's `@current-release` resolver must agree on every title
list, across a turnover and on patch milestones."""
import sys
import unittest
from pathlib import Path
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parent))

import gh_issue
import l1_post
import release_milestone
import watch_lane_posts
from test_gh_call_guard import setUpModule  # noqa: F401

ROWS = (
    (["0.3", "Later"], "0.3"),
    (["0.4", "Later"], "0.4"),
    (["3.2.1", "3.3", "Platform"], "3.2.1"),
    (["3.9", "3.10"], "3.9"),
    (["Later"], None),
    ([], None),
    (["v3.0", "3.0-rc", "3.1"], "3.1"),
)


def _belt(titles):
    found = [{"title": t, "state": "open"} for t in titles]
    watch_lane_posts._TICK_RELEASE.clear()
    try:
        with mock.patch.object(watch_lane_posts.gh_read, "milestones", return_value=found):
            return watch_lane_posts._current_release("o/r")
    finally:
        watch_lane_posts._TICK_RELEASE.clear()


class OneDefinition(unittest.TestCase):
    def test_every_reader_agrees(self):
        for titles, want in ROWS:
            with self.subTest(titles=titles):
                self.assertEqual(release_milestone.current_release(titles), want)
                self.assertEqual(l1_post.current_release_milestone(titles), want)
                self.assertEqual(_belt(titles), want)

    def test_a_release_key_compares_numbers_not_text(self):
        titles = ["1.0", "0.10", "0.9", "1.0.1"]
        self.assertEqual(sorted(titles, key=release_milestone.release_key),
                         ["0.9", "0.10", "1.0", "1.0.1"])

    def test_the_filing_gate_turns_over_with_the_belt(self):
        """After 0.3 closes, 0.4 owes a handoff (not parking) and Later parks."""
        titles = ["0.4", "Later"]
        self.assertFalse(gh_issue.is_parking_milestone("0.4", titles))
        self.assertTrue(gh_issue.is_parking_milestone("Later", titles))
        self.assertEqual(_belt(titles), "0.4")

    def test_active_titles_keeps_its_three_states(self):
        """harmonic-forge#2301: a set, an empty set for no list, None for unresolved."""
        token = release_milestone.CURRENT_RELEASE
        for entries, titles, want in (
                ((token,), ["3.10", "3.9", "Later"], {"3.9"}),
                ((token, "Platform"), ["3.9", "Platform"], {"3.9", "Platform"}),
                ((token, "Platform"), ["Later"], {"Platform"}),
                (("Platform",), ["3.9"], {"Platform"}),
                ((), ["3.9"], frozenset()),
                ((token,), ["Later"], None)):
            with self.subTest(entries=entries, titles=titles):
                self.assertEqual(release_milestone.active_titles(entries, titles), want)


if __name__ == "__main__":
    unittest.main()
