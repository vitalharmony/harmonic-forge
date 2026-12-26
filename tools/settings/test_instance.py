#!/usr/bin/env python3
"""Instance settings and the zone-literal check (harmonic-forge#1505)."""
from __future__ import annotations

import ast
import os
import shutil
import subprocess
import sys
import tempfile
import unittest
from datetime import datetime, timezone as dt_timezone
from pathlib import Path
from unittest import mock
from zoneinfo import ZoneInfo

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE))

import check_zone_literals as C  # noqa: E402
import instance as I  # noqa: E402

REPO = HERE.parents[1]


class Accessor(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.env = mock.patch.dict(os.environ, {"XDG_CONFIG_HOME": self.tmp.name, "HOME": self.tmp.name})
        self.env.start()
        self.addCleanup(self.env.stop)

    def _write(self, text: str) -> None:
        path = Path(self.tmp.name) / "harmonic-forge" / "instance.toml"
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(text, encoding="utf-8")

    def test_a_missing_file_returns_the_default_reported_as_defaulted(self):
        self.assertEqual(I.timezone(), (ZoneInfo("America/Los_Angeles"), True))

    def test_a_missing_key_returns_the_default_reported_as_defaulted(self):
        self._write('other = "x"\n')
        self.assertEqual(I.timezone(), (ZoneInfo("America/Los_Angeles"), True))

    def test_a_valid_zone_is_returned(self):
        self._write('timezone = "America/New_York"\n')
        self.assertEqual(I.timezone(), (ZoneInfo("America/New_York"), False))

    def test_an_invalid_zone_raises_naming_the_value(self):
        self._write('timezone = "Mars/Olympus"\n')
        with self.assertRaises(ValueError) as raised:
            I.timezone()
        self.assertIn("Mars/Olympus", str(raised.exception))

    def test_an_empty_xdg_config_home_falls_back_to_dot_config(self):
        with mock.patch.dict(os.environ, {"XDG_CONFIG_HOME": "", "HOME": self.tmp.name}):
            self.assertEqual(I.config_path(), Path(self.tmp.name) / ".config" / "harmonic-forge" / "instance.toml")

    def test_the_settings_file_is_never_inside_the_repo_and_is_never_written(self):
        self.assertFalse(I.config_path().resolve().is_relative_to(REPO.resolve()))
        before = sorted(p for p in Path(self.tmp.name).rglob("*"))
        I.timezone()
        self.assertEqual(sorted(p for p in Path(self.tmp.name).rglob("*")), before)


class PathSafety(unittest.TestCase):
    def test_a_directory_at_the_settings_path_is_an_error_not_a_default(self):
        with tempfile.TemporaryDirectory() as tmp, mock.patch.dict(os.environ, {"XDG_CONFIG_HOME": tmp}):
            (Path(tmp) / "harmonic-forge" / "instance.toml").mkdir(parents=True)
            with self.assertRaises(ValueError):
                I.timezone()

    def test_a_settings_path_inside_the_repo_is_refused(self):
        with mock.patch.dict(os.environ, {"XDG_CONFIG_HOME": str(REPO / "tools")}):
            with self.assertRaises(ValueError):
                I.config_path()

    def test_a_settings_path_inside_another_checkout_is_refused(self):
        with tempfile.TemporaryDirectory() as tmp:
            (Path(tmp) / ".git").write_text("gitdir: elsewhere\n", encoding="utf-8")
            with mock.patch.dict(os.environ, {"XDG_CONFIG_HOME": str(Path(tmp) / "cfg")}):
                with self.assertRaises(ValueError):
                    I.config_path()

    def test_a_dangling_git_symlink_still_marks_a_checkout(self):
        with tempfile.TemporaryDirectory() as tmp:
            (Path(tmp) / ".git").symlink_to(Path(tmp) / "gone")
            with mock.patch.dict(os.environ, {"XDG_CONFIG_HOME": str(Path(tmp) / "cfg")}):
                with self.assertRaises(ValueError):
                    I.config_path()

    def test_a_dangling_symlink_is_an_error_not_a_default(self):
        with tempfile.TemporaryDirectory() as tmp, mock.patch.dict(os.environ, {"XDG_CONFIG_HOME": tmp}):
            path = Path(tmp) / "harmonic-forge" / "instance.toml"
            path.parent.mkdir(parents=True)
            path.symlink_to(Path(tmp) / "gone.toml")
            with self.assertRaises(ValueError):
                I.timezone()

    def test_a_file_where_the_config_directory_should_be_is_an_error(self):
        with tempfile.TemporaryDirectory() as tmp, mock.patch.dict(os.environ, {"XDG_CONFIG_HOME": tmp}):
            (Path(tmp) / "harmonic-forge").write_text("not a directory\n", encoding="utf-8")
            with self.assertRaises(ValueError):
                I.timezone()

    def test_a_relative_xdg_config_home_is_ignored(self):
        with tempfile.TemporaryDirectory() as tmp, mock.patch.dict(os.environ, {"XDG_CONFIG_HOME": "tools", "HOME": tmp}):
            self.assertEqual(I.config_path(), Path(tmp) / ".config" / "harmonic-forge" / "instance.toml")

    def test_reading_an_existing_file_leaves_it_unchanged(self):
        with tempfile.TemporaryDirectory() as tmp, mock.patch.dict(os.environ, {"XDG_CONFIG_HOME": tmp}):
            path = Path(tmp) / "harmonic-forge" / "instance.toml"
            path.parent.mkdir(parents=True)
            path.write_text('timezone = "Europe/Berlin"\n', encoding="utf-8")
            before = path.read_bytes()
            I.timezone()
            self.assertEqual(path.read_bytes(), before)


class CheckoutTripwire(unittest.TestCase):
    """harmonic-forge#1525 sticky-wicket reforge: an instance.toml inside any
    git checkout refuses, as #1505 made it, even where that checkout ignores
    the file. A relaxation fails here and comes in through its own issue
    (harmonic-forge#1523), never inside another one."""

    @unittest.skipUnless(shutil.which("git"), "git is required")
    def test_a_checkout_whose_gitignore_lists_the_file_still_refuses(self):
        with tempfile.TemporaryDirectory() as tmp:
            home = Path(tmp)
            env = {k: v for k, v in os.environ.items() if not k.startswith("GIT_")}
            subprocess.run(["git", "-C", str(home), "init", "-q", "."], check=True,
                           capture_output=True, env=env)
            (home / ".gitignore").write_text(".config/harmonic-forge/instance.toml\n", encoding="utf-8")
            path = home / ".config" / "harmonic-forge" / "instance.toml"
            path.parent.mkdir(parents=True)
            path.write_text('lane_hook_overlay = "operator"\n', encoding="utf-8")
            check = subprocess.run(["git", "-C", str(home), "check-ignore", "-q", "--", str(path)],
                                   capture_output=True, env=env)
            self.assertEqual(check.returncode, 0, "fixture: git must report the file ignored")
            with mock.patch.dict(os.environ, {"HOME": str(home), "XDG_CONFIG_HOME": str(home / ".config")}):
                with self.assertRaisesRegex(ValueError, "must live outside any git checkout"):
                    I.config_path()
                with self.assertRaisesRegex(ValueError, "must live outside any git checkout"):
                    I.lane_hook_overlay()

    def test_instance_imports_no_subprocess(self):
        tree = ast.parse((HERE / "instance.py").read_text(encoding="utf-8"))
        imported = set()
        for node in ast.walk(tree):
            if isinstance(node, ast.Import):
                imported |= {a.name.split(".")[0] for a in node.names}
            elif isinstance(node, ast.ImportFrom) and node.module:
                imported.add(node.module.split(".")[0])
        self.assertNotIn("subprocess", imported)


class LaneHookOverlay(unittest.TestCase):
    """`lane_hook_overlay()` has no default (harmonic-forge#1525)."""

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.env = mock.patch.dict(os.environ, {"XDG_CONFIG_HOME": self.tmp.name, "HOME": self.tmp.name})
        self.env.start()
        self.addCleanup(self.env.stop)
        self.path = Path(self.tmp.name) / "harmonic-forge" / "instance.toml"

    def _write(self, text: str) -> None:
        self.path.parent.mkdir(parents=True, exist_ok=True)
        self.path.write_text(text, encoding="utf-8")

    def _refusal(self) -> str:
        with self.assertRaises(ValueError) as raised:
            I.lane_hook_overlay()
        message = str(raised.exception)
        self.assertIn(str(self.path), message)
        return message

    def test_each_declared_value_is_returned_with_its_path(self):
        for value in ("operator", "belt", "learning", "none"):
            with self.subTest(value=value):
                self._write(f'lane_hook_overlay = "{value}"\n')
                self.assertEqual(I.lane_hook_overlay(), (value, self.path))

    def test_a_missing_file_refuses_as_not_declared(self):
        message = self._refusal()
        self.assertIn("not declared", message)
        self.assertIn('lane_hook_overlay = "operator"', message)
        self.assertIn('lane_hook_overlay = "none"', message)
        self.assertIn("harmonic-forge#1525", message)

    def test_a_missing_key_refuses_as_not_declared(self):
        self._write('timezone = "America/New_York"\n')
        self.assertIn("not declared", self._refusal())

    def test_any_other_value_refuses_naming_the_choices(self):
        for literal in ('"yes"', '""', '"Operator"', '"operator "', "true", "1", '["operator"]'):
            with self.subTest(literal=literal):
                self._write(f"lane_hook_overlay = {literal}\n")
                message = self._refusal()
                self.assertIn("must be one of operator, belt, learning, none", message)

    def test_a_side_is_off_only_when_a_valid_value_leaves_it_out(self):
        """harmonic-forge#2158: a broken or missing setting never reads as off."""
        for text, belt, learning in (
                (None, True, True), ('lane_hook_overlay = "operator"', True, True),
                ('lane_hook_overlay = "belt"', True, False), ('lane_hook_overlay = "learning"', False, True),
                ('lane_hook_overlay = "none"', False, False), ('lane_hook_overlay = "Belt"', True, True),
                ('lane_hook_overlay = ["none"]', True, True), ("lane_hook_overlay = ", True, True)):
            with self.subTest(text=text):
                if text is not None:
                    self._write(text + "\n")
                self.assertEqual((I.side_on("belt"), I.side_on("learning")), (belt, learning))
        self.path.unlink()
        self.path.mkdir()
        self.assertEqual((I.side_on("belt"), I.side_on("learning")), (True, True))

    def test_the_path_errors_timezone_raises_also_refuse_the_overlay(self):
        self.path.mkdir(parents=True)
        with self.assertRaisesRegex(ValueError, "not a file"):
            I.lane_hook_overlay()

    def test_an_unparseable_file_refuses(self):
        self._write("lane_hook_overlay = \n")
        with self.assertRaisesRegex(ValueError, "cannot read"):
            I.lane_hook_overlay()

    def test_timezone_is_unchanged_by_the_overlay_key(self):
        self._write('lane_hook_overlay = "operator"\n')
        self.assertEqual(I.timezone(), (ZoneInfo("America/Los_Angeles"), True))
        self._write('lane_hook_overlay = "none"\ntimezone = "Europe/Berlin"\n')
        self.assertEqual(I.timezone(), (ZoneInfo("Europe/Berlin"), False))


class LocalTime(unittest.TestCase):
    """`local_time()`, the one display formatter for a stored UTC instant
    (harmonic-forge#1951). Each test pins the zone by patching `timezone()`."""

    NOW = datetime(2026, 12, 15, 10, 0, tzinfo=dt_timezone.utc)

    def _zone(self, name: str):
        return mock.patch.object(I, "timezone", return_value=(ZoneInfo(name), False))

    def test_a_day_in_another_year_carries_its_year(self):
        """harmonic-forge#1951 pass 2: a corrected reply never drops the year."""
        with self._zone("America/Los_Angeles"):
            self.assertEqual(I.local_time("2025-12-15T16:09:52Z", now=self.NOW),
                             "Mon Dec 15 2025 8:09 AM PST (16:09Z)")
            self.assertEqual(I.local_time("2026-12-14T16:09:52Z", now=self.NOW),
                             "Mon Dec 14 8:09 AM PST (16:09Z)")

    def test_a_utc_string_shows_local_time_then_utc(self):
        with self._zone("America/Los_Angeles"):
            self.assertEqual(I.local_time("2026-12-15T16:09:52Z", now=self.NOW),
                             "8:09 AM PST (16:09Z)")

    def test_a_plus_zero_offset_and_an_aware_datetime_read_the_same(self):
        with self._zone("America/Los_Angeles"):
            self.assertEqual(I.local_time("2026-12-15T16:09:52+00:00", now=self.NOW),
                             "8:09 AM PST (16:09Z)")
            self.assertEqual(I.local_time(datetime(2026, 12, 15, 16, 9, 52, tzinfo=dt_timezone.utc),
                                          now=self.NOW), "8:09 AM PST (16:09Z)")

    def test_a_summer_instant_shows_the_daylight_abbreviation(self):
        july = datetime(2026, 7, 15, 10, 0, tzinfo=dt_timezone.utc)
        with self._zone("America/Los_Angeles"):
            self.assertEqual(I.local_time("2026-07-15T16:09:52Z", now=july),
                             "9:09 AM PDT (16:09Z)")

    def test_another_day_is_prefixed_with_its_local_date(self):
        with self._zone("America/Los_Angeles"):
            self.assertEqual(I.local_time("2026-12-17T01:30:00Z", now=self.NOW),
                             "Wed Dec 16 5:30 PM PST (01:30Z)")

    def test_a_non_default_zone_is_used(self):
        with self._zone("Europe/Berlin"):
            self.assertEqual(I.local_time("2026-12-15T16:09:52Z", now=self.NOW),
                             "5:09 PM CET (16:09Z)")

    def test_an_unparseable_or_naive_value_is_returned_unchanged(self):
        with self._zone("America/Los_Angeles"):
            for value in ("soon", "", "2026-12-15T16:09:52", None):
                self.assertEqual(I.local_time(value, now=self.NOW), str(value))

    def test_a_bad_timezone_setting_falls_back_to_utc_and_never_raises(self):
        with mock.patch.object(I, "timezone", side_effect=ValueError("bad zone")):
            self.assertEqual(I.local_time("2026-12-15T16:09:52Z", now=self.NOW),
                             "2026-12-15 16:09Z UTC")


class ZoneLiteralCheck(unittest.TestCase):
    def _tree(self, files: dict[str, str]) -> Path:
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        root = Path(tmp.name)
        for rel, text in files.items():
            (root / rel).parent.mkdir(parents=True, exist_ok=True)
            (root / rel).write_text(text, encoding="utf-8")
        return root

    def test_a_planted_literal_fails_in_every_spelling(self):
        for source in ('from zoneinfo import ZoneInfo\nZoneInfo("Europe/Paris")\n',
                       'from zoneinfo import ZoneInfo\nZoneInfo(key="Europe/Paris")\n',
                       'import zoneinfo\nzoneinfo.ZoneInfo("Europe/Paris")\n',
                       'from zoneinfo import ZoneInfo as Z\nZ("Europe/Paris")\n',
                       'import zoneinfo as zi\nzi.ZoneInfo("Europe/Paris")\n',
                       'from zoneinfo import ZoneInfo\nZoneInfo.no_cache("Europe/Paris")\n',
                       'from zoneinfo import ZoneInfo\nZoneInfo("Europe/" + "Paris")\n',
                       'from zoneinfo import ZoneInfo\nc = "Paris"\nZoneInfo(f"Europe/{c}")\n',
                       'from zoneinfo import ZoneInfo\nZoneInfo(*[], "Europe/Paris")\n',
                       'from zoneinfo import ZoneInfo\nZoneInfo(*["Europe/Paris"])\n'):
            with self.subTest(source=source):
                files, hits = C.scan(self._tree({"tools/x/y.py": source}))
                self.assertEqual(files, 1)
                self.assertEqual(len(hits), 1)
                self.assertTrue(hits[0].startswith("tools/x/y.py:"))

    def test_a_test_file_is_not_exempt_unless_named(self):
        source = 'from zoneinfo import ZoneInfo\nZoneInfo("Europe/Paris")\n'
        # A clean sibling keeps the parsed-file count above zero, so only the hit can fail this.
        tree = self._tree({"tools/x/test_b.py": source, "tools/x/clean.py": "x = 1\n"})
        self.assertEqual(C.scan(tree)[1], ["tools/x/test_b.py:2"])

    def test_a_scan_of_zero_files_fails(self):
        self.assertEqual(C.main(["--root", str(self._tree({"README.md": "x\n"}))]), 1)

    def test_a_tree_of_only_exempt_files_parses_zero_and_fails(self):
        self.assertEqual(C.main(["--root", str(self._tree({"tools/settings/instance.py": "x = 1\n"}))]), 1)

    def test_a_none_fallback_is_not_a_literal_zone(self):
        source = "from zoneinfo import ZoneInfo\ndef f(z):\n    return ZoneInfo(z or None)\n"
        self.assertEqual(C.main(["--root", str(self._tree({"tools/x/y.py": source}))]), 0)

    def test_documented_blind_spot_a_zone_held_in_a_constant_is_not_caught(self):
        # Pinned on purpose: the docstring names this as out of scope (a tripwire, not dataflow).
        source = "from zoneinfo import ZoneInfo\nTZ = 'Europe/Paris'\nZoneInfo(TZ)\n"
        self.assertEqual(C.main(["--root", str(self._tree({"tools/x/y.py": source}))]), 0)

    def test_the_docstring_states_the_rule_the_scan_enforces(self):
        # Post-verdict survivor: the stated rule must not drift from the code.
        doc = " ".join(C.__doc__.split())
        self.assertIn("anywhere in ANY of its arguments, starred and keyword ones included", doc)

    def test_the_real_tree_has_no_hardcoded_zone(self):
        self.assertEqual(C.main(["--root", str(REPO)]), 0)


if __name__ == "__main__":
    unittest.main()
