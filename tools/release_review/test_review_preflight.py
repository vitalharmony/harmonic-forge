"""The release review's preflight conditions (harmonic-forge#1788)."""
from __future__ import annotations

import subprocess
import sys
import unittest
from pathlib import Path
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parent))
from review_fixtures import FORGE, HRSE, NOW, git
from test_review import VERSIONS, Case as ReviewCase
import review_preflight


class Conditions(ReviewCase):
    def setUp(self) -> None:
        super().setUp()
        self.fresh_telemetry()
        self.guard_programs(*VERSIONS)

    def fails(self, condition: str, *args: str) -> None:
        before = sorted(self.root.rglob("*"))
        code, shown = self.run_review("--to", "v0.4.0", *args)
        failed = [line for line in shown.splitlines() if "| FAIL |" in line]
        self.assertEqual((code, len(failed)), (1, 1), shown)
        self.assertTrue(failed[0].startswith(f"| {condition} |"), shown)
        self.assertEqual(shown.count("| PASS |"), 7, shown)
        self.assertEqual(sorted(self.root.rglob("*")), before)

    def test_all_eight_hold_on_the_fixture(self):
        code, shown = self.run_review("--to", "v0.4.0", "--preflight-only")
        self.assertEqual((code, shown.count("| PASS |")), (0, 8), shown)
        self.assertEqual(list(self.root.iterdir()), [])

    def test_no_grant_fails(self):
        self.grants.clear()
        self.root.rmdir()
        self.fails("open-issues snapshot")
        self.assertFalse(self.root.exists())

    def test_every_repo_is_checked_and_not_only_the_first(self):
        other = self.checkout("hrse", HRSE)
        both = review_preflight.Facts([(FORGE, self.forge), (HRSE, other)], self.root, self.root / "x", "opus", 0,
                                      NOW, "", False)
        review_preflight._scan(both)
        self.snapshot(HRSE, "open-issues").unlink()
        with self.assertRaisesRegex(review_preflight.Failed, HRSE):
            review_preflight._scan(both)
        both.repos[1] = (HRSE, Path("/proc"))
        with self.assertRaisesRegex(review_preflight.Failed, HRSE):
            review_preflight._filesystem(both)

    def test_a_complete_snapshot_of_a_repo_with_no_open_issue_passes(self):
        self.write_snapshot(FORGE, pages=[{"items": []}])
        self.assertEqual(self.run_review("--to", "v0.4.0")[0], 0)
        self.assertEqual([r for r in self.read("forge-v0.4.0")["rows"] if r["kind"] == "issue"], [])

    def test_a_stale_a_truncated_an_empty_and_a_missing_snapshot_fail(self):
        for change in ({"fetched_at": 0}, {"truncated": True}, {"pages": []}):
            with self.subTest(change):
                self.write_snapshot(FORGE, **change)
                self.fails("open-issues snapshot")
        self.snapshot(FORGE, "open-issues").unlink()
        self.fails("open-issues snapshot")

    def test_an_earlier_ledger_that_does_not_parse_fails(self):
        for text in ("{", '{"measures": []}', '{"schema": 1, "repos": [], "rows": []}',
                     '{"repo": "a/b", "sha": "abc", "review_date": "Dec 1, 2026"}'):
            with self.subTest(text):
                self.write(self.root, "forge-v0.3.0/ledger.json", text)
                self.fails("range and earlier ledgers")

    def test_a_range_end_that_does_not_resolve_fails(self):
        self.fails("range and earlier ledgers", "--from", "v9.9.0")
        git(self.forge, "tag", "-d", "v0.4.0")
        self.fails("range and earlier ledgers")

    def test_another_filesystem_fails(self):
        with mock.patch.object(review_preflight, "existing_parent", lambda path: Path("/proc")), \
                mock.patch.object(review_preflight.measure, "run", self.outside_work_tree()):
            self.fails("filesystem")

    @staticmethod
    def outside_work_tree():
        guarded = review_preflight.measure.run
        return lambda argv, cwd=None: (subprocess.CompletedProcess(argv, 128, "", "")
                                       if "--is-inside-work-tree" in argv else guarded(argv, cwd))

    def test_an_unknown_and_a_codex_family_fail(self):
        self.fails("model", "--family", "nosuch")
        self.fails("model", "--family", "sol")

    def test_a_helper_that_cannot_run_fails(self):
        with mock.patch.object(review_preflight, "CROSS_FAMILY", Path("tools/nosuch.sh")):
            self.fails("cross-family")

    def test_a_program_that_does_not_answer_fails(self):
        guarded = review_preflight.measure.run
        for program, condition in (("claude", "model"), ("codex", "cross-family")):
            silent = lambda argv, cwd=None, program=program: (
                subprocess.CompletedProcess(argv, 127, "", "not found") if argv[0] == program else guarded(argv, cwd))
            with self.subTest(program), mock.patch.object(review_preflight.measure, "run", silent):
                self.fails(condition)

    def test_old_and_absent_telemetry_fail(self):
        self.fresh_telemetry("2026-12-28T11:59:00Z")
        self.fails("telemetry")
        (self.top / "store/events/a/b/llm-usage/2026-12.jsonl").unlink()
        self.fails("telemetry")

    def test_an_input_that_cannot_be_read_fails_and_the_rest_is_still_checked(self):
        part = next((self.top / "store").rglob("llm-usage/*.jsonl"))
        part.chmod(0)
        self.addCleanup(part.chmod, 0o600)
        code, shown = self.run_review("--to", "v0.4.0", "--preflight-only")
        self.assertEqual(code, 1)
        self.assertRegex(shown, r"\| telemetry \| FAIL \|")
        self.assertIn("| agent count | PASS |", shown)

    def test_an_output_folder_that_holds_a_review_fails_and_other_files_do_not(self):
        for name in ("release.md", "diff.json"):  # a killed run can leave the second one
            self.write(self.root, f"forge-v0.4.0/{name}", "{}")
        self.assertEqual(self.run_review("--to", "v0.4.0", "--preflight-only")[0], 0)
        self.write(self.root, "forge-v0.4.0/ledger.json", "{}")
        self.fails("output folder")

    def test_too_many_agents_fail(self):
        self.fails("agent count", "--agents", "6")


del ReviewCase

if __name__ == "__main__":
    unittest.main()
