"""The release review's preflight conditions (harmonic-forge#1788)."""
from __future__ import annotations

import subprocess
import sys
import unittest
from pathlib import Path
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parent))
from review_fixtures import FORGE, git  # noqa: E402
from test_review import VERSIONS, Case as ReviewCase  # noqa: E402
import review_preflight  # noqa: E402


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
        self.fails("open-issues snapshot")

    def test_a_stale_a_truncated_an_empty_and_a_missing_snapshot_fail(self):
        for change in ({"fetched_at": 0}, {"truncated": True}, {"pages": [{"items": []}]}):
            with self.subTest(change):
                self.write_snapshot(FORGE, **change)
                self.fails("open-issues snapshot")
        self.snapshot(FORGE, "open-issues").unlink()
        self.fails("open-issues snapshot")

    def test_an_earlier_ledger_that_does_not_parse_fails(self):
        for text in ("{", '{"measures": []}', '{"schema": 1, "repos": [], "rows": []}'):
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
            silent = lambda argv, cwd=None, program=program: (  # noqa: E731
                subprocess.CompletedProcess(argv, 127, "", "not found") if argv[0] == program else guarded(argv, cwd))
            with self.subTest(program), mock.patch.object(review_preflight.measure, "run", silent):
                self.fails(condition)

    def test_old_and_absent_telemetry_fail(self):
        self.fresh_telemetry("2026-12-28T11:59:00Z")
        self.fails("telemetry")
        (self.top / "store/events/a/b/llm-usage/2026-12.jsonl").unlink()
        self.fails("telemetry")

    def test_an_output_folder_that_holds_a_review_fails_and_other_files_do_not(self):
        self.write(self.root, "forge-v0.4.0/release.md", "notes")
        self.assertEqual(self.run_review("--to", "v0.4.0", "--preflight-only")[0], 0)
        for name in ("ledger.json", "diff.json"):
            with self.subTest(name):
                path = self.write(self.root, f"forge-v0.4.0/{name}", "{}")
                self.fails("output folder")
                path.unlink()

    def test_too_many_agents_fail(self):
        self.fails("agent count", "--agents", "6")


del ReviewCase

if __name__ == "__main__":
    unittest.main()
