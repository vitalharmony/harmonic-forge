"""harmonic-forge#2164: one record per account of what is left in both GitHub
budgets, written from the headers of calls that already happen."""
import json
import os
import sys
import tempfile
import time
import unittest
from pathlib import Path
from unittest import mock

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE))
sys.path.insert(0, str(HERE.parent / "telemetry"))
import _etag_cache  # noqa: E402
import belt_mechanics  # noqa: E402
import extract_threads  # noqa: E402
import gh_budget as B  # noqa: E402
import gh_scan_patterns  # noqa: E402

ME = "vitalharmony"


def headers(remaining, resource="core", reset=None, eol="\r\n") -> str:
    return eol.join(["HTTP/2.0 200 OK", "X-Ratelimit-Limit: 5000", f"X-Ratelimit-Remaining: {remaining}",
                     f"X-Ratelimit-Reset: {int(reset or time.time() + 1800)}",
                     f"X-Ratelimit-Resource: {resource}", "", ""])


class Case(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        env = mock.patch.dict(os.environ, {"HOME": tmp.name, "XDG_CACHE_HOME": tmp.name})
        env.start()
        self.addCleanup(env.stop)
        for name in ("GH_CONFIG_DIR", "GH_ACCT_HOME", "LANE", "GH_TOKEN", "GITHUB_TOKEN"):
            os.environ.pop(name, None)

    def left(self, account=ME, resource="core"):
        figure = B.read(account)[resource]
        return figure and figure["remaining"]


class Record(Case):
    def test_both_budgets_are_kept_side_by_side(self):
        B.note(ME, headers(1862))
        B.note(ME, headers(4836, "graphql", eol="\n"))
        self.assertEqual((self.left(), self.left(resource="graphql")), (1862, 4836))
        figure = B.read(ME)["core"]
        self.assertEqual(figure["limit"], 5000)
        self.assertLess(figure["age"], 5)

    def test_two_accounts_never_share_a_figure(self):
        B.note(ME, headers(10))
        B.note("harmonicarchitect", headers(4000))
        self.assertEqual((self.left(), self.left("harmonicarchitect"), self.left("other")), (10, 4000, None))

    def test_the_lane_slots_of_one_account_share_one(self):
        B.note(f"{ME}-lane1", headers(77))
        self.assertEqual([self.left(name) for name in (ME, f"{ME}-lane2", f"{ME}-lane3")], [77] * 3)

    def test_a_passed_reset_is_not_current(self):
        B.note(ME, headers(4000, reset=time.time() - 1))
        self.assertIsNone(self.left())

    def test_a_figure_from_the_future_is_not_current(self):
        B.note(ME, headers(4000))
        with mock.patch.object(B.time, "time", return_value=time.time() - 600):
            self.assertIsNone(self.left())

    def test_an_unreadable_record_is_unknown(self):
        B.note(ME, headers(4000))
        good = json.loads(B.record_path(ME).read_text())["core"]
        for text in ("", "{", "[]", '{"core": 5}', '{"core": {}}', json.dumps({"core": {**good, "remaining": "x"}}),
                     json.dumps({"core": {**good, "remaining": None}})):
            with self.subTest(text):
                B.record_path(ME).write_text(text)
                self.assertEqual(B.read(ME), {"core": None, "graphql": None})
        B.note(ME, headers(3999))
        self.assertEqual(self.left(), 3999)

    def test_headers_without_a_whole_figure_store_nothing(self):
        whole = headers(5)
        for text in ("", "HTTP/2.0 200 OK\r\n\r\n", whole.replace("Resource: core", "Resource: search"),
                     whole.replace("X-Ratelimit-Remaining: 5\r\n", ""), whole.replace("Remaining: 5", "Remaining: x")):
            with self.subTest(text):
                B.note(ME, text)
                self.assertFalse(B.record_path(ME).exists())

    def test_the_last_block_of_a_redirect_counts(self):
        B.note(ME, headers(9) + headers(8))
        self.assertEqual(self.left(), 8)

    def test_note_never_raises(self):
        (Path(os.environ["HOME"]) / ".claude").write_text("a file, not a folder")
        B.note(ME, headers(5))
        self.assertIsNone(self.left())

    def test_the_folder_is_private_and_holds_no_leftovers(self):
        B.note(ME, headers(5))
        folder = B.record_path(ME).parent
        self.assertEqual(folder.stat().st_mode & 0o777, 0o700)
        self.assertEqual(sorted(p.name for p in folder.iterdir()), [f"{ME}.json", f"{ME}.lock"])

    def test_the_newest_response_wins_over_a_later_reset_and_a_lower_use(self):
        """The belts' log of 12-19, 22:40Z: one stray answer with a later reset
        said 28 used, between answers that said 475 to 614. On 10-15 use fell
        from 827 to 2 inside one window."""
        soon, later = time.time() + 600, time.time() + 3000
        for used, reset in ((475, soon), (28, later), (614, soon), (827, soon), (2, soon)):
            B.note(ME, headers(5000 - used, reset=reset))
            self.assertEqual(self.left(), 5000 - used)


class Writers(Case):
    def answer(self, module):
        self.calls = []

        def run(argv, **_kwargs):
            self.calls.append(argv)
            return mock.Mock(stdout=headers(1234) + "[]", stderr="", returncode=0)
        return mock.patch.object(module.subprocess, "run", side_effect=run)

    def test_a_belt_read_reaches_the_file_the_shim_reads(self):
        with self.answer(_etag_cache):
            _etag_cache.gh_as_raw(ME, ["api", "repos/o/r"])
            os.environ["GH_CONFIG_DIR"] = f"/any/{ME}-lane2"
            self.assertEqual(gh_scan_patterns.budget()[0], 1234)
        self.assertEqual(len(self.calls), 1, "the reading cost an extra request")

    def test_a_counted_belt_call_is_noted(self):
        with self.answer(belt_mechanics):
            belt_mechanics.gh_as("harmonicarchitect", ["api", "repos/o/r"], counter=belt_mechanics.CallCounter())
        self.assertEqual((self.left("harmonicarchitect"), self.left()), (1234, None))

    def test_a_belt_call_that_asks_for_headers_itself_is_noted(self):
        """`watch_lane_posts._http_status` passes its own `--include`."""
        for flag in ("--include", "-i"):
            with self.subTest(flag), self.answer(belt_mechanics):
                B.note(ME, headers(4000))
                out = belt_mechanics.gh_as(ME, ["api", flag, "repos/o/r"], counter=belt_mechanics.CallCounter())
                self.assertEqual(self.left(), 1234)
                self.assertTrue(out.startswith("HTTP/"), "the caller asked for the headers")

    def test_a_call_with_no_slot_never_writes_a_named_accounts_record(self):
        with self.answer(gh_scan_patterns):
            self.assertEqual(gh_scan_patterns.budget()[0], 1234)
        self.assertIsNone(self.left())
        B.note(ME, headers(4000))
        self.assertEqual(gh_scan_patterns.budget()[0], 1234, "it read a named account's figure")

    def test_a_page_the_thread_extractor_reads_is_noted(self):
        os.environ["GH_CONFIG_DIR"] = "/any/harmonicarchitect"
        with self.answer(extract_threads):
            extract_threads.rest_get("repos/o/r/issues")
        self.assertEqual((self.left("harmonicarchitect"), self.left()), (1234, None))


class ExtractorCost(Case):
    """Outside a lane, only the `gh` shim adds a token: a call to the real `gh` gets no headers."""

    def setUp(self):
        super().setUp()
        self.remaining, self.fail, self.calls = 4200, False, []
        os.environ["GH_CONFIG_DIR"] = f"/any/{ME}"
        run = mock.patch.object(extract_threads.subprocess, "run", side_effect=self.gh)
        run.start()
        self.addCleanup(run.stop)

    def gh(self, argv, **_kwargs):
        self.calls.append(argv)
        if argv[0] != "gh" or self.fail:
            return mock.Mock(stdout="", stderr="no token", returncode=4)
        if any("If-None-Match" in a for a in argv):
            return mock.Mock(stdout=headers(self.remaining).replace("200 OK", "304 Not Modified"),
                             stderr="", returncode=1)
        self.remaining -= 1
        return mock.Mock(stdout=headers(self.remaining).replace("\r\n\r\n", '\r\nEtag: "x"\r\n\r\n') + "[]",
                         stderr="", returncode=0)

    def cost(self):
        before = extract_threads.core_remaining()
        for page in range(3):
            extract_threads.rest_get(f"repos/o/r/issues/{page}/comments")
        return before - extract_threads.core_remaining()

    def test_the_cost_is_the_pages_read(self):
        self.assertEqual(self.cost(), 3)
        self.assertFalse([argv for argv in self.calls if "rate_limit" in argv])

    def test_a_saved_figure_never_enters_the_cost(self):
        B.note(ME, headers(4799))
        self.assertEqual(self.cost(), 3)

    def test_a_failed_reading_is_unknown(self):
        self.fail = True
        with mock.patch.object(B.time, "time", return_value=time.time() - 5):
            B.note(ME, headers(4799))
        self.assertIsNone(extract_threads.core_remaining())

    def test_a_reading_that_was_not_stored_is_unknown(self):
        with mock.patch.object(B.time, "time", return_value=time.time() - 5):
            B.note(ME, headers(4799))
        with mock.patch.object(B, "note"):
            self.assertIsNone(extract_threads.core_remaining())


if __name__ == "__main__":
    unittest.main()
