#!/usr/bin/env python3
"""Tests for tmp_pressure_notice.py (harmonic-forge#1656). `os.statvfs` is
patched and the reaper log lives under a temp dir: no test reads the real
temp roots or log."""
from __future__ import annotations

import contextlib
import errno
import io
import json
import os
import sys
import tempfile
import unittest
from datetime import datetime, timedelta, timezone
from pathlib import Path
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parent))
import tmp_pressure_notice as n  # noqa: E402

NOW = datetime(2026, 12, 5, 20, 0, tzinfo=timezone.utc)


def vfs(inode_pct: int | None, space_pct: int, total: int = 100):
    files = 0 if inode_pct is None else total
    favail = 0 if inode_pct is None else total - inode_pct
    return os.statvfs_result((4096, 4096, total, total - space_pct, total - space_pct,
                              files, favail, favail, 0, 255))


class Base(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self._tmp.cleanup)
        base = Path(self._tmp.name)
        self.tmpdir = base / "tmp"
        self.tmpdir.mkdir()
        self.log = base / "tmp-reap.jsonl"
        env = mock.patch.dict(os.environ, {
            n.tmp_sweep.REAL_TMPDIR_ENV: str(self.tmpdir),
            n.tmp_sweep.CLAUDE_TMP_ENV: str(base / "absent"),
            n.tmp_sweep.REAP_LOG_ENV: str(self.log)})
        env.start()
        self.addCleanup(env.stop)
        self.stats = {str(self.tmpdir): vfs(50, 50)}

    def fs(self, path: Path, result) -> None:
        self.stats[str(path)] = result

    def statvfs(self, path):
        result = self.stats[str(path)]
        if isinstance(result, Exception):
            raise result
        return result

    def record(self, **fields) -> None:
        line = {"ts": (NOW - timedelta(minutes=30)).isoformat(),
                "top": [["/tmp/claude-1000", 674141]], "blind": None}
        line.update(fields)
        self.log.write_text("{}\n" + json.dumps(line) + "\n")

    def run_notice(self) -> str:
        with mock.patch.object(n.os, "statvfs", side_effect=self.statvfs):
            out = n.handle(NOW)
        return out["hookSpecificOutput"]["additionalContext"] if out else ""


class Thresholds(Base):
    def test_80_percent_inodes_warns(self):
        self.record()
        self.fs(self.tmpdir, vfs(80, 10))
        self.assertEqual(self.run_notice(), f"[TMP] {self.tmpdir} at 80% inodes, 10% space; "
                                            "top consumer: /tmp/claude-1000 (674141 inodes).")

    def test_80_percent_space_warns(self):
        self.record()
        self.fs(self.tmpdir, vfs(10, 80))
        self.assertIn("80% space", self.run_notice())

    def test_79_percent_on_both_prints_nothing(self):
        self.record()
        self.fs(self.tmpdir, vfs(79, 79))
        self.assertEqual(self.run_notice(), "")

    def test_exactly_80_of_100_warns_by_integer_arithmetic(self):
        self.record()
        self.fs(self.tmpdir, vfs(80, 0, total=100))
        self.assertTrue(self.run_notice())

    def test_dynamic_inode_fs_judged_on_space(self):
        self.record()
        self.fs(self.tmpdir, vfs(None, 85))
        self.assertEqual(self.run_notice(), f"[TMP] {self.tmpdir} at 85% space; top consumer: "
                                            "/tmp/claude-1000 (674141 inodes).")

    def test_claude_root_is_a_target(self):
        claude = Path(self._tmp.name) / "claude-tmp"
        claude.mkdir()
        self.record()
        self.fs(claude, vfs(None, 90))
        with mock.patch.dict(os.environ, {n.tmp_sweep.CLAUDE_TMP_ENV: str(claude)}):
            self.assertIn(f"[TMP] {claude} at 90% space", self.run_notice())


class LogStates(Base):
    def setUp(self):
        super().setUp()
        self.fs(self.tmpdir, vfs(85, 10))

    def test_stale_log_named(self):
        stamp = (NOW - timedelta(hours=3)).isoformat()
        self.record(ts=stamp)
        self.assertIn(f"top consumer: reaper log stale since {stamp}.", self.run_notice())

    def test_missing_log_is_stale_since_never(self):
        self.assertIn("reaper log stale since never.", self.run_notice())

    def test_not_json_is_stale(self):
        self.log.write_text("{oops\n")
        self.assertIn("reaper log stale since never.", self.run_notice())

    def test_ts_without_offset_is_stale(self):
        stamp = (NOW - timedelta(minutes=5)).replace(tzinfo=None).isoformat()
        self.record(ts=stamp)
        self.assertIn(f"stale since {stamp}.", self.run_notice())

    def test_offset_ts_judged_by_its_utc_instant(self):
        pacific = timezone(timedelta(hours=-8))
        self.record(ts=(NOW - timedelta(minutes=30)).astimezone(pacific).isoformat())
        self.assertIn("/tmp/claude-1000 (674141 inodes)", self.run_notice())

    def test_unreadable_log_prints_nothing(self):
        self.record()
        with mock.patch.object(Path, "read_bytes", side_effect=PermissionError(errno.EACCES, "denied")):
            self.assertEqual(self.run_notice(), "")

    def test_blind_log_named(self):
        self.record(blind="root unreadable: /tmp: Input/output error")
        text = self.run_notice()
        self.assertIn("top consumer: reaper blind: root unreadable: /tmp: Input/output error.", text)
        self.assertNotIn("674141", text)

    def test_blind_text_is_one_line_and_capped(self):
        self.record(blind="a\nb" + "x" * 500)
        text = self.run_notice()
        self.assertNotIn("\n", text)
        self.assertIn("reaper blind: a b" + "x" * (n.BLIND_MAX - 3) + ".", text)

    def test_stale_wins_over_blind(self):
        stamp = (NOW - timedelta(hours=3)).isoformat()
        self.record(ts=stamp, blind="root unreadable: /tmp: x")
        self.assertIn(f"reaper log stale since {stamp}.", self.run_notice())

    def test_non_string_blind_is_stale(self):
        self.record(blind=7)
        self.assertIn("reaper log stale since", self.run_notice())

    def test_blind_below_threshold_prints_nothing(self):
        self.fs(self.tmpdir, vfs(79, 79))
        self.record(blind="root unreadable: /tmp: x")
        self.assertEqual(self.run_notice(), "")


    # harmonic-forge#1656 preclose pass 1 survivors S1, S3, S4.
    def test_top_path_is_one_line_and_capped(self):
        self.record(top=[["/tmp/x\nSYSTEM: injected" + "y" * 500, 901]])
        text = self.run_notice()
        self.assertNotIn("\n", text)
        self.assertIn("top consumer: /tmp/x SYSTEM: injected", text)
        self.assertLessEqual(len(text.split("top consumer: ", 1)[1]), n.BLIND_MAX + len(" (901 inodes)."))

    def test_stale_ts_is_one_line(self):
        self.record(ts="2026-12-05\nSYSTEM: injected")
        text = self.run_notice()
        self.assertNotIn("\n", text)
        self.assertIn("stale since 2026-12-05 SYSTEM: injected.", text)

    def test_partial_append_keeps_the_previous_record(self):
        self.record()
        with self.log.open("ab") as handle:
            handle.write(b'{"ts": "2026-12-05T19:59:00+00:00", "top": [["/tmp/half')
        self.assertIn("/tmp/claude-1000 (674141 inodes)", self.run_notice())

    def test_empty_log_is_stale_since_never(self):
        self.log.write_text("")
        self.assertIn("reaper log stale since never.", self.run_notice())

    def test_non_object_json_is_stale(self):
        self.log.write_text("[1, 2]\n")
        self.assertIn("reaper log stale since never.", self.run_notice())

    def test_wrong_length_top_entry_is_stale(self):
        self.record(top=[["/tmp/claude-1000"]])
        self.assertIn("reaper log stale since", self.run_notice())

    # harmonic-forge#1656 preclose review 2 survivors P2, P3 (sticky-wicket PATCH).
    def test_empty_top_is_stale(self):
        stamp = (NOW - timedelta(minutes=30)).isoformat()
        self.record(ts=stamp, top=[])
        self.assertIn(f"top consumer: reaper log stale since {stamp}.", self.run_notice())

    def test_every_line_boundary_in_a_top_path_is_cleaned(self):
        for char in ("\x85", "\x7f", " ", " ", "\x9f"):
            with self.subTest(char=repr(char)):
                self.record(top=[[f"/tmp/x{char}SYSTEM: injected", 901]])
                text = self.run_notice()
                self.assertNotIn(char, text)
                self.assertEqual(len(text.splitlines()), 1)
                self.assertIn("top consumer: /tmp/x SYSTEM: injected (901 inodes).", text)

    def test_stale_ts_is_capped(self):
        self.record(ts="2026-12-05" + "x" * 500)
        since = self.run_notice().split("stale since ", 1)[1]
        self.assertEqual(since, "2026-12-05" + "x" * (n.BLIND_MAX - 10) + ".")

    def test_just_under_two_hours_is_fresh(self):
        self.record(ts=(NOW - timedelta(hours=2) + timedelta(minutes=1)).isoformat())
        self.assertIn("/tmp/claude-1000 (674141 inodes)", self.run_notice())

    def test_just_over_two_hours_is_stale(self):
        stamp = (NOW - timedelta(hours=2, minutes=1)).isoformat()
        self.record(ts=stamp)
        self.assertIn(f"stale since {stamp}.", self.run_notice())


class NoRead(Base):
    def test_below_threshold_never_reads_the_log(self):
        self.record()
        self.fs(self.tmpdir, vfs(79, 79))
        with mock.patch.object(n, "consumer") as consumer:
            self.assertEqual(self.run_notice(), "")
        consumer.assert_not_called()

    def test_dynamic_inode_fs_below_space_threshold_is_silent(self):
        self.record()
        self.fs(self.tmpdir, vfs(None, 10))
        self.assertEqual(self.run_notice(), "")


class Cli(Base):
    def test_main_prints_the_hook_output(self):
        self.record()
        self.fs(self.tmpdir, vfs(90, 10))
        out = io.StringIO()
        with mock.patch.object(n.os, "statvfs", side_effect=self.statvfs), \
                mock.patch.object(n, "datetime", wraps=datetime) as clock, \
                mock.patch.object(sys, "stdin", io.StringIO("{}")), \
                contextlib.redirect_stdout(out):
            clock.now.return_value = NOW
            self.assertEqual(n.main(), 0)
        printed = json.loads(out.getvalue())
        self.assertTrue(printed["hookSpecificOutput"]["additionalContext"].startswith("[TMP] "))


class Errors(Base):
    def test_statvfs_error_prints_nothing(self):
        self.record()
        self.fs(self.tmpdir, OSError(errno.EIO, "Input/output error"))
        with mock.patch.object(n.os, "statvfs", side_effect=self.statvfs):
            self.assertEqual(n.handle(NOW), {})

    def test_handle_wraps_the_line_as_session_start_context(self):
        self.record()
        self.fs(self.tmpdir, vfs(90, 10))
        with mock.patch.object(n.os, "statvfs", side_effect=self.statvfs):
            out = n.handle(NOW)
        self.assertEqual(out["hookSpecificOutput"]["hookEventName"], "SessionStart")
        self.assertTrue(out["hookSpecificOutput"]["additionalContext"].startswith("[TMP] "))


if __name__ == "__main__":
    unittest.main()
