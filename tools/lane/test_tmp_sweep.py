"""harmonic-forge#1600 and #1653: the temp reaper removes only the current
user's stale trees under its four rules, keeps anything with a recent entry,
another owner, a symlink, another device or a non-session shape, logs each run
with the top 10 inode consumers under a lock and a 500-line cap, and is
installed as an hourly user timer. Every path here is a scratch dir: no test
touches the real temp roots or log.

The #1653 pass-1 PATCH: a tree is removed only when one predicate proves it
stale and unused, in the scan and again under the tree's flock. ctime counts,
and `os.utime` cannot set ctime back, so the clock moves forward instead:
each test's `now` is a day and an hour past the real time, every real ctime is
old against it, and `age()` makes an entry fresh or stale by its mtime alone.

The #1653 REFORGE (operator ruling D3): no /proc process scan. A tree goes only
on a positive signal: rule 2's lease released (the candidate flock succeeds), or
an age the operator or the vendor accepted. `pytest-of-<user>` is never a
candidate, and an unreadable mountinfo is a blind run, reported as such."""
from __future__ import annotations

import contextlib
import errno
import fcntl
import io
import json
import os
import pwd
import subprocess
import sys
import tempfile
import threading
import time
import unittest
from datetime import datetime
from pathlib import Path
from unittest.mock import patch

_LANE = Path(__file__).resolve().parent
_TOOLS = _LANE.parent
sys.path.insert(0, str(_LANE))
import tmp_sweep

OLD = 3 * 60 * 60
DAY_OLD = 25 * 60 * 60
CLOCK_MARGIN = 3600
SESSION_ID = "6d63593f-1c2b-4f0e-9a1d-0123456789ab"
OTHER_SESSION_ID = "3a59e923-c77c-434b-84b7-fe299f5efbeb"

_GUARD: contextlib.ExitStack | None = None


def setUpModule() -> None:
    """Belt and braces: even a test that forgets its own env never reaches the real paths."""
    global _GUARD
    _GUARD = contextlib.ExitStack()
    scratch = Path(_GUARD.enter_context(tempfile.TemporaryDirectory(prefix="tmp-sweep-guard-")))
    _GUARD.enter_context(patch.dict(os.environ, {
        tmp_sweep.REAL_TMPDIR_ENV: str(scratch / "realtmp"),
        tmp_sweep.CLAUDE_TMP_ENV: str(scratch / "claude-tmp"),
        tmp_sweep.REAP_LOG_ENV: str(scratch / "state" / "tmp-reap.jsonl"),
    }))


def tearDownModule() -> None:
    if _GUARD is not None:
        _GUARD.close()


class SweepBase(unittest.TestCase):
    def setUp(self) -> None:
        self.scratch = tempfile.TemporaryDirectory(prefix="tmp-sweep-test-")
        self.addCleanup(self.scratch.cleanup)
        self.base = Path(self.scratch.name)
        self.root = self.base / "realtmp"
        self.root.mkdir()
        self.claude_root = self.base / "claude-tmp"
        self.claude_root.mkdir()
        self.log = self.base / "state" / "tmp-reap" / "tmp-reap.jsonl"
        self.now = time.time() + DAY_OLD + CLOCK_MARGIN  # Every real ctime is older than either cutoff.
        self.uid = os.getuid()
        env = {tmp_sweep.REAL_TMPDIR_ENV: str(self.root),
               tmp_sweep.CLAUDE_TMP_ENV: str(self.claude_root),
               tmp_sweep.REAP_LOG_ENV: str(self.log)}
        patcher = patch.dict(os.environ, env)
        patcher.start()
        self.addCleanup(patcher.stop)
        os.environ.pop(tmp_sweep.SOURCE_ENV, None)

    def age(self, path: Path, age: int) -> None:
        """Set every entry under `path`, and `path` itself, to an mtime `age` seconds before `now`."""
        stamp = (self.now - age, self.now - age)
        for root, dirs, files in os.walk(path, topdown=False):
            for name in (*files, *dirs):
                os.utime(os.path.join(root, name), stamp, follow_symlinks=False)
        os.utime(path, stamp, follow_symlinks=False)

    def entry(self, name: str, *, age: int = OLD, parent: Path | None = None) -> Path:
        path = (parent or self.root) / name
        path.mkdir(parents=True)
        (path / "state.json").write_text("{}")
        self.age(path, age)
        return path

    def session(self, root: Path, project: str = "-home-u-proj", sid: str = SESSION_ID, *,
                age: int = DAY_OLD, uid: int | None = None) -> Path:
        path = root / f"claude-{self.uid if uid is None else uid}" / project / sid
        path.mkdir(parents=True)
        (path / "tasks").mkdir()
        (path / "tasks" / "out.txt").write_text("x")
        self.age(path, age)
        return path

    def matches(self, roots: list[Path] | None = None, uid: int | None = None) -> list[tmp_sweep.Match]:
        return tmp_sweep.stale_matches(roots or [self.root], self.now,
                                       self.uid if uid is None else uid)

    def run_main(self, *argv: str) -> str:
        out = io.StringIO()
        with contextlib.redirect_stdout(out), patch.object(tmp_sweep, "_clock", return_value=self.now):
            self.assertEqual(tmp_sweep.main(list(argv)), 0)
        return out.getvalue()

    def sweep(self, roots: list[Path] | None = None, now: float | None = None) -> list[tmp_sweep.Match]:
        """A real (not dry) run's removals; asserts no other run held the lock."""
        result = tmp_sweep.sweep(roots or [self.root], self.now if now is None else now, self.uid, False)
        self.assertIsNotNone(result)
        return result.removed

    def log_lines(self) -> list[dict]:
        return [json.loads(line) for line in self.log.read_text().splitlines()]


class RuleTests(SweepBase):
    def test_stale_mkdtemp_dir_removed(self) -> None:
        stale = self.entry("tmpab_9cdef")
        self.assertEqual(self.matches(), [tmp_sweep.Match("mkdtemp", stale)])
        self.assertEqual(self.sweep(), [tmp_sweep.Match("mkdtemp", stale)])
        self.assertFalse(stale.exists())

    def test_mkdtemp_name_table(self) -> None:
        kept = [self.entry("tmpfresh0_1", age=60),           # modified under 2 hours ago
                self.entry("tmp1234567"),                    # 7 chars
                self.entry("tmpabcdefghi"),                  # 9 chars
                self.entry("tmp-abcdefgh"),                  # `tmp-` prefix
                self.entry("tmpABCDEFGH")]                   # outside [a-z0-9_]
        holder = self.entry("keepnested")
        nested = self.entry("tmpnested01", parent=holder)  # not top level
        self.age(holder, OLD)
        self.assertEqual(self.matches(), [])
        self.sweep()
        for path in (*kept, holder, nested):
            self.assertTrue(path.exists(), path)

    def test_stale_hf_test_run_root_removed(self) -> None:
        stale = self.entry("hf-test-run-abc123")
        fresh = self.entry("hf-test-run-fresh1", age=60)
        self.assertEqual(self.matches(), [tmp_sweep.Match("hf-test-run", stale)])
        self.sweep()
        self.assertFalse(stale.exists())
        self.assertTrue(fresh.exists())

    def test_nested_hf_test_run_kept(self) -> None:
        holder = self.entry("keepholder")
        nested = self.entry("hf-test-run-nested", parent=holder)
        self.age(holder, OLD)
        self.assertEqual(self.matches(), [])
        self.assertTrue(nested.exists())

    def test_stale_node_cache_removed(self) -> None:
        stale = self.entry("node-compile-cache")
        self.assertEqual(self.matches(), [tmp_sweep.Match("regenerable-cache", stale)])
        self.sweep()
        self.assertFalse(stale.exists())

    def test_pytest_basetemp_never_candidate(self) -> None:
        """REFORGE: pytest keeps its own retention, and a live run's basetemp
        has no lease the sweep can read, so `pytest-of-<user>` is never a
        candidate, however old; the aged node cache beside it is."""
        user = pwd.getpwuid(self.uid).pw_name
        basetemp = self.entry(f"pytest-of-{user}", age=DAY_OLD)
        node = self.entry("node-compile-cache", age=DAY_OLD)
        self.assertEqual(self.matches(), [tmp_sweep.Match("regenerable-cache", node)])
        self.assertEqual([m.path for m in self.sweep()], [node])
        self.assertTrue((basetemp / "state.json").exists())

    def test_stale_claude_session_removed_under_both_roots(self) -> None:
        in_tmp = self.session(self.root)
        in_cache = self.session(self.claude_root, sid=OTHER_SESSION_ID)
        roots = [self.root, self.claude_root]
        self.assertEqual(self.matches(roots), [tmp_sweep.Match("claude-session", in_tmp),
                                               tmp_sweep.Match("claude-session", in_cache)])
        self.sweep(roots)
        self.assertFalse(in_tmp.exists())
        self.assertFalse(in_cache.exists())
        self.assertTrue(in_tmp.parent.exists())  # The project dir is never a candidate.

    def test_session_younger_than_24h_kept(self) -> None:
        session = self.session(self.root, age=OLD)  # Past 2 h, short of 24 h.
        self.assertEqual(self.matches(), [])
        self.assertTrue(session.exists())

    def test_other_rules_only_under_the_temp_root(self) -> None:
        kept = [self.entry("tmpab_9cdef", parent=self.claude_root),
                self.entry("hf-test-run-x", parent=self.claude_root),
                self.entry("node-compile-cache", parent=self.claude_root)]
        self.assertEqual(self.matches([self.root, self.claude_root]), [])
        self.sweep([self.root, self.claude_root])
        for path in kept:
            self.assertTrue(path.exists(), path)

    def test_non_session_dirs_kept(self) -> None:
        """Only `claude-<uid>/<-project>/<uuid>` is rule 3: bundled-skills,
        bash-edit-diff, mypy-cache, a non-UUID session name and another uid's
        `claude-` dir are never candidates."""
        base = self.root / f"claude-{self.uid}"
        kept = [self.entry("bundled-skills/" + SESSION_ID, age=DAY_OLD, parent=base),
                self.entry("bash-edit-diff/" + SESSION_ID, age=DAY_OLD, parent=base),
                self.entry("mypy-cache/" + SESSION_ID, age=DAY_OLD, parent=base),
                self.entry("bundled-skills/skill", age=DAY_OLD, parent=base),
                self.entry("-home-u-proj/not-a-session", age=DAY_OLD, parent=base),
                self.entry("-home-u-proj/" + SESSION_ID.upper(), age=DAY_OLD, parent=base),
                self.session(self.root, uid=self.uid + 1)]
        self.age(base, DAY_OLD)
        self.assertEqual(self.matches(), [])
        self.sweep()
        for path in kept:
            self.assertTrue(path.exists(), path)


class GuardTests(SweepBase):
    def stale_set(self) -> list[Path]:
        """One stale match per rule."""
        return [self.entry("tmpab_9cdef"), self.entry("hf-test-run-abc"),
                self.entry("node-compile-cache"), self.session(self.root)]

    def test_every_rule_has_a_stale_match(self) -> None:
        paths = self.stale_set()
        self.assertCountEqual([m.path for m in self.matches()], paths)

    def test_dir_with_one_recent_file_kept(self) -> None:
        """One file newer than the threshold, two levels deep, keeps the whole
        tree, though the dir's own mtime is old."""
        paths = self.stale_set()
        for path in paths:
            deep = path / "a" / "b"
            deep.mkdir(parents=True)
            (deep / "recent.txt").write_text("x")
            old = OLD if "claude-" not in str(path) else DAY_OLD
            for each in (path, path / "a"):
                os.utime(each, (self.now - old, self.now - old))
            os.utime(deep, (self.now - old, self.now - old))
            os.utime(deep / "recent.txt", (self.now - 60, self.now - 60))
        self.assertEqual(self.matches(), [])
        self.sweep()
        for path in paths:
            self.assertTrue((path / "a" / "b" / "recent.txt").exists(), path)

    def test_recent_dir_mtime_alone_keeps_the_tree(self) -> None:
        stale = self.entry("tmpab_9cdef")
        os.utime(stale, (self.now - 60, self.now - 60))
        self.assertEqual(self.matches(), [])

    def test_other_users_dir_kept(self) -> None:
        """P6: the directory's owner varies, not the sweeping uid, at each level:
        the top-level candidate, `claude-<uid>`, the project, the session, and
        the predicate's own `fstat` of the candidate."""
        real_lstat, real_fstat = tmp_sweep._lstat, os.fstat
        project = self.root / f"claude-{self.uid}" / "-home-u-proj"
        levels = {"candidate": self.root / "tmpab_9cdef", "claude-uid": project.parent,
                  "project": project, "session": project / SESSION_ID}
        for level, foreign in levels.items():
            with self.subTest(level=level):
                top, session = self.entry("tmpab_9cdef"), self.session(self.root)

                def fake(path, foreign=str(foreign)):
                    info = real_lstat(path)
                    if os.fspath(path) != foreign:
                        return info
                    fields = list(info[:10])
                    fields[4] = info.st_uid + 1
                    return os.stat_result(fields)

                with patch.object(tmp_sweep, "_lstat", side_effect=fake):
                    removed = [m.path for m in self.sweep()]
                kept = top if level == "candidate" else session
                self.assertNotIn(kept, removed)
                self.assertTrue(kept.exists(), kept)
                self.assertEqual(len(removed), 1)  # The other one, at a level not patched.
                for path in (top, project.parent):
                    tmp_sweep.shutil.rmtree(path, ignore_errors=True)
        with self.subTest(level="fstat"):
            stale = self.entry("tmpab_9cdef")

            def foreign_fstat(fd):
                info = real_fstat(fd)
                fields = list(info[:10])
                fields[4] = info.st_uid + 1
                return os.stat_result(fields)

            with patch.object(tmp_sweep, "_fstat", side_effect=foreign_fstat):
                self.assertEqual(self.sweep(), [])
            self.assertTrue(stale.exists())

    def test_symlink_kept(self) -> None:
        """A symlink is never a candidate, at the top level or as a session, and
        its target survives."""
        target = self.entry("target", parent=self.base)
        link = self.root / "tmplinkxyz0"
        link.symlink_to(target, target_is_directory=True)
        project = self.root / f"claude-{self.uid}" / "-home-u-proj"
        project.mkdir(parents=True)
        session_link = project / SESSION_ID
        session_link.symlink_to(target, target_is_directory=True)
        for each in (link, session_link):
            os.utime(each, (self.now - DAY_OLD, self.now - DAY_OLD), follow_symlinks=False)
        self.age(self.root / f"claude-{self.uid}", DAY_OLD)
        self.age(target, DAY_OLD)
        self.assertEqual(self.matches(), [])
        self.sweep()
        for path in (link, session_link, target / "state.json"):
            self.assertTrue(os.path.lexists(path), path)

    def test_walk_stays_on_device(self) -> None:
        """A tree holding a mount point is never a candidate: the walk never
        leaves the candidate's device, and removal never reaches into another."""
        stale = self.entry("tmpab_9cdef")
        mount = stale / "mnt"
        mount.mkdir()
        (mount / "data.bin").write_text("x")
        self.age(stale, OLD)
        real = tmp_sweep._lstat

        def fake(path):
            info = real(path)
            if os.fspath(path) == str(mount):
                fields = list(info[:10])
                fields[2] = info.st_dev + 1
                return os.stat_result(fields)
            return info

        with patch.object(tmp_sweep, "_lstat", side_effect=fake):
            self.assertEqual(self.matches(), [])
            self.assertEqual(self.sweep(), [])
        self.assertTrue((mount / "data.bin").exists())

    def test_roots_with_the_same_realpath_swept_once(self) -> None:
        link = self.base / "claude-tmp-link"
        link.symlink_to(self.root, target_is_directory=True)
        session = self.session(self.root)
        with patch.dict(os.environ, {tmp_sweep.CLAUDE_TMP_ENV: str(link)}):
            self.assertEqual(tmp_sweep.sweep_roots(), [self.root])
        self.assertEqual(tmp_sweep.sweep_roots(), [self.root, self.claude_root])
        with patch.dict(os.environ, {tmp_sweep.CLAUDE_TMP_ENV: str(self.base / "absent")}):
            self.assertEqual(tmp_sweep.sweep_roots(), [self.root])
        with patch.dict(os.environ, {tmp_sweep.CLAUDE_TMP_ENV: str(link)}):
            self.assertEqual(self.run_main(), "tmp-sweep: removed 1\n")
        self.assertFalse(session.exists())
        self.assertEqual(len(self.log_lines()[-1]["roots"]), 1)

    def locked_stale(self, name: str, mode: int = 0o500) -> Path:
        """A stale match holding a subdir of `mode` with a file, as a test killed
        between its chmod and its restore leaves behind."""
        stale = self.entry(name)
        locked = stale / "locked"
        locked.mkdir()
        (locked / "state.json").write_text("{}")
        self.age(stale, OLD)
        locked.chmod(mode)
        self.addCleanup(lambda: locked.chmod(0o700) if locked.exists() else None)
        return stale

    def test_unwritable_subdir_is_repaired_and_removed(self) -> None:
        """#1600 round-1 survivor 1: a searchable subdir with no write bit is
        repaired before removal. (A mode-000 one now keeps its tree: P1.)"""
        stale = self.locked_stale("tmplocked01")
        self.assertEqual([m.path for m in self.sweep()], [stale])
        self.assertFalse(stale.exists())

    def test_an_unremovable_dir_is_not_counted(self) -> None:
        """#1600 round-1 survivor 1: when repair is impossible the dir stays, the
        count is 0, and the CLI prints nothing on stdout."""
        stale = self.locked_stale("tmplocked02")
        with patch.object(tmp_sweep.os, "chmod", side_effect=PermissionError(errno.EPERM, "denied")), \
                contextlib.redirect_stderr(io.StringIO()):
            self.assertEqual(self.sweep(), [])
            self.assertEqual(self.run_main(), "")
        self.assertTrue(stale.exists())

    def test_unlistable_subdir_keeps_tree(self) -> None:
        """P1: a subdir `listdir` cannot read (0o300; mode 000 alike) is unknown
        contents, so the whole tree is kept."""
        stale = self.locked_stale("tmplocked03", 0o300)
        self.assertEqual(self.sweep(), [])
        self.assertTrue((stale / "locked").exists())

    def test_unstattable_child_keeps_tree(self) -> None:
        """P1: a child whose `lstat` fails with anything but ENOENT keeps the tree."""
        stale = self.locked_stale("tmplocked04", 0o600)
        self.assertEqual(self.sweep(), [])
        self.assertTrue((stale / "locked").exists())

    def test_unexpected_error_keeps_tree(self) -> None:
        """P1: an `fstat` error, or an error the walk did not foresee, keeps the tree."""
        stale = self.entry("tmpab_9cdef")
        with patch.object(tmp_sweep, "_fstat", side_effect=OSError(errno.EIO, "I/O error")):
            self.assertEqual(self.sweep(), [])
        real = tmp_sweep._lstat
        with patch.object(tmp_sweep, "_lstat",
                          side_effect=lambda p: (_ for _ in ()).throw(RuntimeError("boom"))
                          if os.fspath(p).endswith("state.json") else real(p)):
            self.assertEqual(self.sweep(), [])
        self.assertTrue(stale.exists())

    def test_missing_root_removes_nothing(self) -> None:
        result = tmp_sweep.sweep([self.root / "absent"], self.now, self.uid, False)
        self.assertEqual(result.removed, [])
        self.assertTrue(result.unread[0].startswith(tmp_sweep.BLIND_ROOT))


class CliAndLogTests(SweepBase):
    def test_cli_prints_only_when_it_removed_something(self) -> None:
        self.entry("tmpfresh0_1", age=60)
        self.assertEqual(self.run_main(), "")
        self.entry("tmpstale_01")
        self.assertIn("tmpstale_01", self.run_main("--dry-run"))
        self.assertEqual(self.run_main(), "tmp-sweep: removed 1\n")
        self.assertEqual(self.run_main(), "")

    def test_dry_run_removes_nothing_and_logs_nothing(self) -> None:
        paths = [self.entry("tmpab_9cdef"), self.entry("hf-test-run-abc"),
                 self.entry("node-compile-cache"), self.session(self.claude_root)]
        out = self.run_main("--dry-run")
        for rule, path in zip(("mkdtemp", "hf-test-run", "regenerable-cache", "claude-session"), paths):
            self.assertIn(f"{rule}: {path}\n", out)
            self.assertTrue(path.exists(), path)
        self.assertIn("tmp-sweep --dry-run: 4 stale owned match(es)", out)
        self.assertFalse(self.log.exists())
        self.assertFalse(self.log.parent.exists())

    def test_each_run_logs_one_line(self) -> None:
        self.entry("tmpab_9cdef")
        self.run_main()
        self.run_main()
        lines = self.log_lines()
        self.assertEqual(len(lines), 2)
        first = lines[0]
        self.assertEqual(sorted(first), ["blind", "errors", "removed", "roots", "source", "top", "ts"])
        self.assertIsNone(first["blind"])
        self.assertEqual(first["errors"], 0)
        self.assertEqual(first["removed"], 1)
        self.assertEqual(lines[1]["removed"], 0)
        self.assertEqual(first["source"], "tick")
        self.assertIsNotNone(datetime.fromisoformat(first["ts"]).utcoffset())
        self.assertEqual([r["path"] for r in first["roots"]], [str(self.root), str(self.claude_root)])
        for root in first["roots"]:
            self.assertEqual(sorted(root), ["inode_pct", "path", "space_pct"])

    def test_source_is_timer_only_from_the_unit(self) -> None:
        """A lane's tmux inherits the user session's INVOCATION_ID, so that is a
        tick; only the unit's own variable marks a timer run."""
        with patch.dict(os.environ, {"INVOCATION_ID": "abc123"}):
            self.run_main()
        self.assertEqual(self.log_lines()[-1]["source"], "tick")
        with patch.dict(os.environ, {tmp_sweep.SOURCE_ENV: "timer"}):
            self.run_main()
        self.assertEqual(self.log_lines()[-1]["source"], "timer")

    def test_zero_inode_total_logs_null(self) -> None:
        """btrfs reports f_files == 0: the percentage is null, not a ZeroDivisionError."""
        self.assertIsNone(tmp_sweep._pct(0, 0, 0))
        self.assertEqual(tmp_sweep._pct(100, 60, 60), 40.0)

    def test_log_capped_at_500_lines(self) -> None:
        self.log.parent.mkdir(parents=True)
        self.log.write_text("".join(f'{{"n": {i}}}\n' for i in range(tmp_sweep.LOG_MAX_LINES)))
        self.run_main()
        lines = self.log.read_text().splitlines()
        self.assertEqual(len(lines), tmp_sweep.LOG_MAX_LINES)
        self.assertEqual(json.loads(lines[0]), {"n": 1})
        self.assertIn("top", json.loads(lines[-1]))
        self.assertEqual(sorted(p.name for p in self.log.parent.iterdir()),
                         ["tmp-reap.jsonl", "tmp-reap.jsonl.lock"])

    def test_log_names_top_consumers(self) -> None:
        for i in range(12):
            directory = self.root / f"keep{i:02d}"
            directory.mkdir()
            for j in range(i):
                (directory / f"f{j}").write_text("x")
        session = self.session(self.root, age=60)  # 1 + tasks + out.txt = 3
        for j in range(30):
            (session / f"s{j}").write_text("x")
        self.age(session, 60)  # Fresh against the moved clock, so it stays to be counted.
        self.run_main()
        top = self.log_lines()[-1]["top"]
        self.assertEqual(len(top), 10)
        self.assertEqual([count for _, count in top], sorted((c for _, c in top), reverse=True))
        self.assertEqual(top[0][0], str(self.root / f"claude-{self.uid}"))
        self.assertEqual(top[0][1], 1 + 1 + 33)  # claude-<uid>, the project, the session tree.
        self.assertEqual(top[1], [str(session), 33])
        self.assertEqual(top[2], [str(self.root / "keep11"), 12])

    def test_trim_error_after_append_is_distinct(self) -> None:
        """Pass-1 fix 6: the append lands, then the 500-line trim fails (ENOSPC):
        stderr says the log was written and not trimmed, never `log not written`."""
        self.log.parent.mkdir(parents=True)
        self.log.write_text("{}\n" * tmp_sweep.LOG_MAX_LINES)
        err = io.StringIO()
        with patch.object(tmp_sweep.tempfile, "mkstemp",
                          side_effect=OSError(errno.ENOSPC, "No space left on device")), \
                contextlib.redirect_stderr(err):
            self.run_main()
        self.assertIn("tmp-sweep: log written, not trimmed:", err.getvalue())
        self.assertNotIn("log not written", err.getvalue())
        lines = self.log.read_text().splitlines()
        self.assertEqual(len(lines), tmp_sweep.LOG_MAX_LINES + 1)
        self.assertIn("top", json.loads(lines[-1]))

    def test_hard_links_count_once(self) -> None:
        """Pass-1 fix 7: inode counts are distinct (st_dev, st_ino), so five hard
        links to one file count as one inode."""
        tree = self.root / "keeplinks"
        tree.mkdir()
        (tree / "f0").write_text("x")
        for i in range(1, 5):
            os.link(tree / "f0", tree / f"f{i}")
        self.assertEqual(tmp_sweep.count_entries(tree), 2)  # The dir and one file.

    def test_log_append_waits_for_the_lock(self) -> None:
        self.log.parent.mkdir(parents=True)
        lock = open(self.log.parent / "tmp-reap.jsonl.lock", "a")
        self.addCleanup(lock.close)
        fcntl.flock(lock, fcntl.LOCK_EX)
        writer = threading.Thread(target=tmp_sweep.append_log, args=({"n": 1}, self.log))
        writer.start()
        writer.join(0.3)
        self.assertTrue(writer.is_alive())
        self.assertFalse(self.log.exists())
        fcntl.flock(lock, fcntl.LOCK_UN)
        writer.join(10)
        self.assertEqual(self.log_lines(), [{"n": 1}])

    def test_log_error_never_fails_the_sweep(self) -> None:
        stale = self.entry("tmpab_9cdef")
        blocker = self.base / "blocker"
        blocker.write_text("a file, so the log dir cannot be made")
        err = io.StringIO()
        with patch.dict(os.environ, {tmp_sweep.REAP_LOG_ENV: str(blocker / "x" / "log.jsonl")}), \
                contextlib.redirect_stderr(err):
            self.assertEqual(self.run_main(), "tmp-sweep: removed 1\n")
        self.assertFalse(stale.exists())
        self.assertIn("tmp-sweep: log not written", err.getvalue())

    def test_default_paths(self) -> None:
        env = {k: v for k, v in os.environ.items()
               if k not in (tmp_sweep.REAP_LOG_ENV, tmp_sweep.CLAUDE_TMP_ENV)}
        with patch.dict(os.environ, env, clear=True):
            self.assertEqual(tmp_sweep.reap_log(),
                             Path.home() / ".claude/state/tmp-reap/tmp-reap.jsonl")
            self.assertEqual(tmp_sweep.claude_tmp_root(), Path.home() / ".cache/claude-tmp")

    def test_a_full_temp_dir_is_still_the_root(self) -> None:
        """#1600 round-1 survivor 3: ENOSPC on gettempdir()'s write probe in
        TMPDIR must not move the sweep to another dir."""
        real_open = os.open

        def full(path, *args, **kwargs):
            if str(path).startswith(str(self.root)):
                raise OSError(errno.ENOSPC, "No space left on device", str(path))
            return real_open(path, *args, **kwargs)

        env = {k: v for k, v in os.environ.items() if k != tmp_sweep.REAL_TMPDIR_ENV}
        env["TMPDIR"] = str(self.root)
        with patch.dict(os.environ, env, clear=True), patch.object(tempfile, "tempdir", None), \
                patch("os.open", side_effect=full):
            self.assertEqual(tmp_sweep.sweep_root(), self.root)
        del env["TMPDIR"]
        with patch.dict(os.environ, env, clear=True):
            self.assertEqual(tmp_sweep.sweep_root(), Path("/tmp"))

    def test_import_and_sweep_never_probe_temp_space(self) -> None:
        """#1600 round-2 survivor: with /tmp full, any import-time `gettempdir()`
        probe kills the sweeper before it scans. An isolated interpreter whose
        probe raises must import, sweep and log cleanly, the log trim included."""
        stale = self.entry("tmpprobe_01")
        self.log.parent.mkdir(parents=True)
        self.log.write_text("{}\n" * tmp_sweep.LOG_MAX_LINES)
        code = (
            "import sys, tempfile\n"
            "def probe(*a, **k):\n"
            "    raise RuntimeError('temp-space probe called')\n"
            "tempfile._get_default_tempdir = probe\n"
            f"sys.path.insert(0, {str(Path(tmp_sweep.__file__).resolve().parent)!r})\n"
            "import tmp_sweep\n"
            f"tmp_sweep._clock = lambda: {self.now!r}\n"
            "sys.exit(tmp_sweep.main([]))\n"
        )
        result = subprocess.run([sys.executable, "-I", "-c", code], env=dict(os.environ),
                                capture_output=True, text=True, timeout=60)
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(result.stdout, "tmp-sweep: removed 1\n")
        self.assertEqual(result.stderr, "")
        self.assertFalse(stale.exists())
        self.assertEqual(len(self.log.read_text().splitlines()), tmp_sweep.LOG_MAX_LINES)


class EvidenceTests(SweepBase):
    """#1653 pass-1 PATCH P2-P5: removal needs positive proof, re-proved under the lock."""

    def holder(self, code: str, path: Path) -> subprocess.Popen:
        """A child process running `code` with `path` in sys.argv[1]; returns once
        it prints `ready`, so what it holds is in /proc before the sweep."""
        child = subprocess.Popen([sys.executable, "-I", "-c", code, str(path)],
                                 stdout=subprocess.PIPE, text=True)
        self.addCleanup(child.wait)
        self.addCleanup(child.kill)
        self.assertEqual(child.stdout.readline(), "ready\n")
        child.stdout.close()
        return child

    def test_copytree_with_old_mtimes_kept(self) -> None:
        """P2: a tree copied with its old mtimes (`cp -a`, `copytree`) has a fresh
        ctime and is kept. The real clock here: ctime is now."""
        now = time.time() + 60
        copied = self.root / "tmpcopied01"
        copied.mkdir()
        (copied / "state.json").write_text("{}")
        for each in (copied / "state.json", copied):
            os.utime(each, (now - OLD, now - OLD))
        self.assertEqual(self.sweep(now=now), [])
        self.assertTrue(copied.exists())

    def lease_holder(self, parent: Path | None = None) -> tuple[subprocess.Popen, Path]:
        """A child process inside `contained_tempdir` under `parent` (the sweep
        root by default), as a live `mise run check` is; returns it and its
        leased run root."""
        parent = parent or self.root
        code = ("import sys,time; sys.path.insert(0, sys.argv[1]); import run_tests\n"
                "with run_tests.contained_tempdir() as root:\n"
                "    print(root, flush=True); time.sleep(60)\n")
        child = subprocess.Popen([sys.executable, "-I", "-c", code, str(_TOOLS)],
                                 stdout=subprocess.PIPE, text=True,
                                 env={**os.environ, "TMPDIR": str(parent)})
        self.addCleanup(child.wait)
        self.addCleanup(child.kill)
        root = Path(child.stdout.readline().strip())
        child.stdout.close()
        self.assertEqual(root.parent, parent)
        self.assertTrue(root.name.startswith(tmp_sweep.HF_TEST_RUN_PREFIX), root)
        return child, root

    def test_leased_test_run_root_kept(self) -> None:
        """K-R1: a live run's root, aged past the floor, is kept because its
        lease is held: the candidate flock fails. The holder is another
        process; no process scan sees it. The aged unleased root beside it goes."""
        _child, leased = self.lease_holder()
        (leased / "state.json").write_text("{}")
        self.age(leased, DAY_OLD)
        control = self.entry("hf-test-run-control", age=DAY_OLD)
        self.assertEqual([m.path for m in self.sweep()], [control])
        self.assertTrue((leased / "state.json").exists())

    def test_root_removed_after_holder_sigkilled(self) -> None:
        """K-R2: the kernel drops the lease on any death, SIGKILL included, so
        the orphaned root, once aged, is removed."""
        child, leased = self.lease_holder()
        (leased / "state.json").write_text("{}")
        child.kill()
        child.wait()
        self.age(leased, DAY_OLD)
        self.assertEqual(self.sweep(), [tmp_sweep.Match("hf-test-run", leased)])
        self.assertFalse(leased.exists())

    def test_sweep_needs_no_process_scan(self) -> None:
        """K-R4: removal reads no process: with PROC holding only
        self/mountinfo, a stale hf-test-run root is still removed."""
        stale = self.entry("hf-test-run-abc123")
        fake = self.base / "proc"
        (fake / "self").mkdir(parents=True)
        (fake / "self" / "mountinfo").write_text(Path("/proc/self/mountinfo").read_text())
        with patch.object(tmp_sweep, "PROC", fake):
            self.assertEqual(self.sweep(), [tmp_sweep.Match("hf-test-run", stale)])
        self.assertFalse(stale.exists())

    def test_blind_run_reported_distinctly(self) -> None:
        """K-R5: an unreadable mountinfo removes nothing, logs a `blind` reason
        and prints one stderr line, unlike a run with nothing stale."""
        stale = self.entry("tmpab_9cdef")
        err = io.StringIO()
        with patch.object(tmp_sweep, "PROC", self.base / "noproc"), contextlib.redirect_stderr(err):
            self.assertEqual(self.run_main(), "")
        self.assertTrue(stale.exists())
        self.assertEqual(err.getvalue(),
                         f"tmp-sweep: blind, removed nothing: {tmp_sweep.BLIND_MOUNTINFO}\n")
        blind = self.log_lines()[-1]
        self.assertEqual((blind["removed"], blind["blind"]), (0, tmp_sweep.BLIND_MOUNTINFO))
        self.assertEqual(self.run_main(), "tmp-sweep: removed 1\n")
        self.assertIsNone(self.log_lines()[-1]["blind"])

    def test_mounted_candidate_kept(self) -> None:
        """P3: devices are compared with the sweep root's, so a candidate that is
        itself on another device is kept. Only the candidate's own stat is
        shifted: its children match the root's device, so the child-level
        compare passes and the candidate-level compare alone keeps it."""
        stale = self.entry("tmpab_9cdef")
        real_lstat, real_fstat = tmp_sweep._lstat, os.fstat

        def shift(info):
            fields = list(info[:10])
            fields[2] = info.st_dev + 1
            return os.stat_result(fields)

        def fake_lstat(path):
            info = real_lstat(path)
            return shift(info) if os.fspath(path) == str(stale) else info

        with patch.object(tmp_sweep, "_lstat", side_effect=fake_lstat), \
                patch.object(tmp_sweep, "_fstat", side_effect=lambda fd: shift(real_fstat(fd))):
            self.assertEqual(self.sweep(), [])
        self.assertTrue(stale.exists())

    def test_candidate_wholly_on_foreign_device_kept(self) -> None:
        """P3: the candidate and every entry under it share one device that is
        not the root's. Each entry matches the candidate's own device, and no
        mount point is listed at or under it, so only the compare against the
        root's device keeps it."""
        stale = self.entry("tmpab_9cdef")
        (stale / "sub").mkdir()
        (stale / "sub" / "out.txt").write_text("x")
        self.age(stale, OLD)
        real_lstat, real_fstat = tmp_sweep._lstat, os.fstat
        inside = str(stale)

        def shift(info):
            fields = list(info[:10])
            fields[2] = info.st_dev + 1
            return os.stat_result(fields)

        def fake_lstat(path):
            info = real_lstat(path)
            name = os.fspath(path)
            return shift(info) if name == inside or name.startswith(inside + "/") else info

        with patch.object(tmp_sweep, "_lstat", side_effect=fake_lstat), \
                patch.object(tmp_sweep, "_fstat", side_effect=lambda fd: shift(real_fstat(fd))), \
                patch.object(tmp_sweep, "read_mounts", return_value=frozenset({"/"})):
            self.assertEqual(self.sweep(), [])
        self.assertTrue((stale / "sub" / "out.txt").exists())

    def test_each_root_judged_by_its_own_device(self) -> None:
        """P3: a candidate is compared with the device of the root it was found
        under, so a session under a second root on another filesystem (/tmp is
        tmpfs, ~/.cache btrfs) is still removed."""
        in_tmp = self.session(self.root)
        in_cache = self.session(self.claude_root, sid=OTHER_SESSION_ID)
        real_lstat, real_fstat, real_stat = tmp_sweep._lstat, os.fstat, os.stat
        cache = str(self.claude_root)

        def shift(info):
            fields = list(info[:10])
            fields[2] = info.st_dev + 1
            return os.stat_result(fields)

        def fake_lstat(path):
            info = real_lstat(path)
            return shift(info) if os.fspath(path).startswith(cache) else info

        def fake_fstat(fd):
            info = real_fstat(fd)
            return shift(info) if os.readlink(f"/proc/self/fd/{fd}").startswith(cache) else info

        def fake_stat(path, *args, **kwargs):
            info = real_stat(path, *args, **kwargs)
            return shift(info) if os.fspath(path) == cache else info

        with patch.object(tmp_sweep, "_lstat", side_effect=fake_lstat), \
                patch.object(tmp_sweep, "_fstat", side_effect=fake_fstat), \
                patch.object(tmp_sweep.os, "stat", side_effect=fake_stat):
            removed = self.sweep([self.root, self.claude_root])
        self.assertCountEqual([m.path for m in removed], [in_tmp, in_cache])

    def test_mount_under_candidate_kept(self) -> None:
        """P3: a mount point at or under the candidate (a same-device bind mount
        included, which no st_dev compare sees) keeps it."""
        stale = self.entry("tmpab_9cdef")
        (stale / "mnt").mkdir()
        self.age(stale, OLD)
        for point in (stale, stale / "mnt"):
            with self.subTest(point=point.name), \
                    patch.object(tmp_sweep, "read_mounts", return_value=frozenset({"/", str(point)})):
                self.assertEqual(self.sweep(), [])
        self.assertTrue(stale.exists())

    def test_mountinfo_escapes_decoded(self) -> None:
        """P3: mountinfo writes a space as \\040; the decoded point is what matches."""
        fake = self.base / "proc"
        (fake / "self").mkdir(parents=True)
        (fake / "self" / "mountinfo").write_text(
            "36 35 98:0 / /mnt/a\\040b rw - ext3 /dev/x rw\n22 1 0:21 / / rw - tmpfs t rw\n")
        with patch.object(tmp_sweep, "PROC", fake):
            self.assertEqual(tmp_sweep.read_mounts(), frozenset({"/mnt/a b", "/"}))

    def test_symlinked_root_bind_mount_kept(self) -> None:
        """K-R6: a root reached through a symlink: mountinfo names the real
        path, so the mount check matches the candidate's realpath form too. A
        same-device bind mount under the candidate keeps it; without it, it goes."""
        real_root = self.base / "real-root"
        real_root.mkdir()
        link_root = self.base / "link-root"
        link_root.symlink_to(real_root, target_is_directory=True)
        stale = self.entry("tmpab_9cdef", parent=link_root)
        (stale / "mnt").mkdir()
        self.age(stale, OLD)
        point = str(real_root / "tmpab_9cdef" / "mnt")
        with patch.object(tmp_sweep, "read_mounts", return_value=frozenset({"/", point})):
            self.assertEqual(self.sweep([link_root]), [])
        self.assertTrue((stale / "mnt").exists())
        with patch.object(tmp_sweep, "read_mounts", return_value=frozenset({"/"})):
            self.assertEqual([m.path for m in self.sweep([link_root])], [stale])

    def test_dry_run_applies_the_lease(self) -> None:
        """Pass-1 fix 1 (AC3): `--dry-run` lists what a real run would remove, so
        a leased hf-test-run root, aged past the floor, is not listed; the aged
        unleased root beside it is, and the probe's lock is released at once."""
        _child, leased = self.lease_holder()
        (leased / "state.json").write_text("{}")
        self.age(leased, DAY_OLD)
        control = self.entry("hf-test-run-control", age=DAY_OLD)
        out = self.run_main("--dry-run")
        self.assertNotIn(str(leased), out)
        self.assertIn(f"hf-test-run: {control}\n", out)
        self.assertIn("tmp-sweep --dry-run: 1 stale owned match(es)", out)
        probe = os.open(control, os.O_RDONLY | os.O_DIRECTORY)
        try:
            fcntl.flock(probe, fcntl.LOCK_EX | fcntl.LOCK_NB)  # Released: no BlockingIOError.
        finally:
            os.close(probe)
        self.assertEqual([m.path for m in self.sweep()], [control])

    def test_dry_run_reports_blind(self) -> None:
        """Pass-1 fix 2: an unreadable mountinfo under `--dry-run` is reported on
        stderr as blind, never as `0 stale owned match(es)`."""
        stale = self.entry("tmpab_9cdef")
        err = io.StringIO()
        with patch.object(tmp_sweep, "PROC", self.base / "noproc"), contextlib.redirect_stderr(err):
            out = self.run_main("--dry-run")
        self.assertEqual(out, "")
        self.assertEqual(err.getvalue(),
                         f"tmp-sweep --dry-run: blind, listed nothing: {tmp_sweep.BLIND_MOUNTINFO}\n")
        self.assertTrue(stale.exists())
        self.assertIn("tmp-sweep --dry-run: 1 stale owned match(es)", self.run_main("--dry-run"))

    def test_nested_leased_root_keeps_its_candidate(self) -> None:
        """Pass-1 fix 4: a live run's hf-test-run root inside an aged rule-1
        candidate (TMPDIR pointed into it) keeps the candidate, under a real run
        and `--dry-run`; a plain flocked dir nested deeper keeps it too."""
        holder = self.entry("tmpholder01")
        _child, leased = self.lease_holder(holder)
        (leased / "state.json").write_text("{}")
        self.age(holder, DAY_OLD)
        self.assertNotIn(str(holder), self.run_main("--dry-run"))
        self.assertEqual(self.sweep(), [])
        self.assertTrue((leased / "state.json").exists())
        other = self.entry("tmpholder02")
        deep = other / "a" / "b"
        deep.mkdir(parents=True)
        self.age(other, DAY_OLD)
        fd = os.open(deep, os.O_RDONLY | os.O_DIRECTORY)
        self.addCleanup(os.close, fd)
        fcntl.flock(fd, fcntl.LOCK_SH)
        self.assertEqual(self.sweep(), [])
        self.assertTrue(deep.exists())
        fcntl.flock(fd, fcntl.LOCK_UN)
        self.assertEqual([m.path for m in self.sweep()], [other])

    def test_recheck_blind_is_reported(self) -> None:
        """Pass-1 fix 5: mountinfo readable at the scan, unreadable at the locked
        recheck: the tree is kept, and the run logs and prints blind, not clean."""
        stale = self.entry("tmpab_9cdef")
        real = tmp_sweep.read_mounts
        calls = []

        def scan_only():
            calls.append(1)
            return real() if len(calls) == 1 else None

        err = io.StringIO()
        with patch.object(tmp_sweep, "read_mounts", side_effect=scan_only), \
                contextlib.redirect_stderr(err):
            self.assertEqual(self.run_main(), "")
        self.assertTrue(stale.exists())
        self.assertGreaterEqual(len(calls), 2)
        self.assertEqual(err.getvalue(),
                         f"tmp-sweep: blind, removed nothing: {tmp_sweep.BLIND_MOUNTINFO}\n")
        self.assertEqual(self.log_lines()[-1]["blind"], tmp_sweep.BLIND_MOUNTINFO)

    def assert_unread(self, path: Path, kind: str | None = None, out: str = "") -> None:
        """A real run and a dry run both name `path` as unread, never clean."""
        reason = f"{kind or tmp_sweep.BLIND_ROOT}: {path}: "
        for argv in (("--dry-run",), ()):
            err = io.StringIO()
            with contextlib.redirect_stderr(err):
                printed = self.run_main(*argv)
            self.assertIn(f"tmp-sweep: blind, skipped: {reason}", err.getvalue())
            if out and argv:
                self.assertIn(out, printed)
        self.assertTrue(self.log_lines()[-1]["blind"].startswith(reason))

    def test_missing_root_is_blind(self) -> None:
        """The open (real run) and stat (dry run) of a root that is not there."""
        missing = self.base / "gone"
        with patch.dict(os.environ, {tmp_sweep.REAL_TMPDIR_ENV: str(missing)}):
            self.assert_unread(missing)

    def test_root_stat_failure_is_blind(self) -> None:
        stale = self.entry("tmpab_9cdef")
        real = os.stat

        def fail_root(path, *args, **kwargs):
            if path == self.root:
                raise OSError(errno.EIO, "Input/output error")
            return real(path, *args, **kwargs)

        with patch.object(tmp_sweep.os, "stat", side_effect=fail_root), \
                patch.object(tmp_sweep.os.path, "realpath", side_effect=os.path.abspath), \
                patch.object(tmp_sweep, "root_usage", return_value={}), \
                patch.object(tmp_sweep.os.path, "isdir", return_value=False):
            self.assert_unread(self.root)
        self.assertTrue(stale.exists())

    def test_root_listing_failure_is_blind(self) -> None:
        stale = self.entry("tmpab_9cdef")
        real = os.listdir

        def fail_root(path):
            if path == self.root:
                raise OSError(errno.EIO, "Input/output error")
            return real(path)

        with patch.object(tmp_sweep.os, "listdir", side_effect=fail_root):
            self.assert_unread(self.root)
        self.assertTrue(stale.exists())

    def test_unreadable_root_does_not_stop_the_other_root(self) -> None:
        other = self.session(self.claude_root)
        missing = self.base / "gone"
        with patch.dict(os.environ, {tmp_sweep.REAL_TMPDIR_ENV: str(missing)}):
            self.assert_unread(missing, out=str(other))
        self.assertFalse(other.exists())

    def assert_locked_dir_is_unread(self, parts: int) -> None:
        stale = self.entry("tmpab_9cdef")
        session = self.session(self.root)
        locked = session.parents[parts]
        locked.chmod(0)
        self.addCleanup(locked.chmod, 0o700)
        self.assert_unread(locked, tmp_sweep.BLIND_DIR)
        self.assertFalse(stale.exists())

    @unittest.skipIf(os.getuid() == 0, "root reads a mode-000 dir")
    def test_unreadable_claude_uid_dir_is_blind(self) -> None:
        self.assert_locked_dir_is_unread(1)

    @unittest.skipIf(os.getuid() == 0, "root reads a mode-000 dir")
    def test_unreadable_project_dir_is_blind(self) -> None:
        self.assert_locked_dir_is_unread(0)

    def test_recheck_blind_after_a_removal_says_nothing_more(self) -> None:
        first, second = self.entry("tmpab_9cdef"), self.entry("tmpzz_9cdef")
        real = tmp_sweep.read_mounts
        calls = []

        def scan_and_first_recheck():
            calls.append(1)
            return real() if len(calls) <= 2 else None

        err = io.StringIO()
        with patch.object(tmp_sweep, "read_mounts", side_effect=scan_and_first_recheck), \
                contextlib.redirect_stderr(err):
            self.assertEqual(self.run_main(), "tmp-sweep: removed 1\n")
        self.assertFalse(first.exists())
        self.assertTrue(second.exists())
        self.assertEqual(err.getvalue(),
                         f"tmp-sweep: blind, removed nothing more: {tmp_sweep.BLIND_MOUNTINFO}\n")

    def test_record_after_a_truncated_line_stays_readable(self) -> None:
        self.log.parent.mkdir(parents=True)
        self.log.write_text('{"ts": "cut')
        self.run_main()
        lines = self.log.read_text().splitlines()
        self.assertEqual(lines[0], '{"ts": "cut')
        self.assertIn("top", json.loads(lines[1]))

    def test_tree_freshened_after_scan_kept(self) -> None:
        """P4: the verdict is re-proved under the lock, so a write between the
        scan and the removal keeps the tree."""
        stale = self.entry("tmpab_9cdef")
        real = tmp_sweep._candidates

        def scan_then_write(*args):
            found = real(*args)
            os.utime(stale / "state.json", (self.now - 60, self.now - 60))
            return found

        with patch.object(tmp_sweep, "_candidates", side_effect=scan_then_write):
            self.assertEqual(self.sweep(), [])
        self.assertTrue(stale.exists())

    def test_flocked_tree_kept(self) -> None:
        """P4: a candidate another holder has flocked is in use, and kept."""
        stale = self.entry("tmpab_9cdef")
        fd = os.open(stale, os.O_RDONLY | os.O_DIRECTORY)
        self.addCleanup(os.close, fd)
        fcntl.flock(fd, fcntl.LOCK_SH)
        self.assertEqual(self.sweep(), [])
        self.assertTrue(stale.exists())
        fcntl.flock(fd, fcntl.LOCK_UN)
        self.assertEqual([m.path for m in self.sweep()], [stale])

    def test_overlapping_runs_count_once(self) -> None:
        """P4: while one run holds the whole-run lock on any root, another
        removes, prints and logs nothing; the run holding it does the counting."""
        stale = self.entry("tmpab_9cdef")
        for held in (self.root, self.claude_root):
            with self.subTest(held=held.name):
                fd = os.open(held, os.O_RDONLY | os.O_DIRECTORY)
                try:
                    fcntl.flock(fd, fcntl.LOCK_EX)
                    self.assertIsNone(tmp_sweep.sweep([self.root, self.claude_root],
                                                      self.now, self.uid, False))
                    self.assertEqual(self.run_main(), "")
                finally:
                    os.close(fd)
                self.assertFalse(self.log.exists())
                self.assertTrue(stale.exists())
        self.assertEqual(self.run_main(), "tmp-sweep: removed 1\n")
        self.assertEqual([line["removed"] for line in self.log_lines()], [1])

    def test_removed_by_another_process_not_counted(self) -> None:
        """P4: only a removal this process performed counts."""
        stale = self.entry("tmpab_9cdef")
        real = tmp_sweep.shutil.rmtree

        def raced(path, **kwargs):
            real(path)  # Another remover gets there first.
            return real(path, **kwargs)

        with patch.object(tmp_sweep.shutil, "rmtree", side_effect=raced):
            self.assertEqual(self.sweep(), [])
        self.assertFalse(stale.exists())

    def test_foreign_owned_empty_subdir_does_not_block_removal(self) -> None:
        """P5: a dir the uid does not own is not chmodded, and a failed chmod
        does not abort a removal rmtree can still do."""
        stale = self.entry("tmpab_9cdef")
        foreign = stale / "foreign"
        foreign.mkdir()
        self.age(stale, OLD)
        real_lstat, real_chmod = tmp_sweep._lstat, os.chmod

        def fake_lstat(path):
            info = real_lstat(path)
            if os.fspath(path) != str(foreign):
                return info
            fields = list(info[:10])
            fields[4] = info.st_uid + 1
            return os.stat_result(fields)

        def fake_chmod(path, mode, *args, **kwargs):
            if os.fspath(path) == str(foreign):
                raise PermissionError(errno.EPERM, "not the owner", str(path))
            return real_chmod(path, mode, *args, **kwargs)

        with patch.object(tmp_sweep, "_lstat", side_effect=fake_lstat), \
                patch.object(tmp_sweep.os, "chmod", side_effect=fake_chmod):
            self.assertEqual([m.path for m in self.sweep()], [stale])
        self.assertFalse(stale.exists())

    def test_removal_error_is_logged(self) -> None:
        """P5: removal errors reach the log line's `errors` and one stderr line."""
        stale = self.locked_stale_for_errors()
        err = io.StringIO()
        with patch.object(tmp_sweep.os, "chmod", side_effect=PermissionError(errno.EPERM, "denied")), \
                contextlib.redirect_stderr(err):
            self.assertEqual(self.run_main(), "")
        self.assertIn("removal error(s)", err.getvalue())
        self.assertGreaterEqual(self.log_lines()[-1]["errors"], 1)
        self.assertEqual(self.log_lines()[-1]["removed"], 0)
        self.assertTrue(stale.exists())

    def locked_stale_for_errors(self) -> Path:
        stale = self.entry("tmpab_9cdef")
        locked = stale / "locked"
        locked.mkdir()
        (locked / "state.json").write_text("{}")
        self.age(stale, OLD)
        locked.chmod(0o500)
        self.addCleanup(lambda: locked.chmod(0o700) if locked.exists() else None)
        return stale


class InstallTests(unittest.TestCase):
    UNITS = _LANE / "systemd"

    def test_unit_files(self) -> None:
        service = (self.UNITS / "forge-tmp-reap.service").read_text()
        timer = (self.UNITS / "forge-tmp-reap.timer").read_text()
        self.assertIn("Type=oneshot\n", service)
        self.assertIn(f"Environment={tmp_sweep.SOURCE_ENV}=timer\n", service)
        self.assertIn("ExecStart=/usr/bin/python3 %h/harmonic-forge/tools/lane/tmp_sweep.py\n", service)
        for line in ("OnCalendar=hourly\n", "Persistent=true\n", "WantedBy=timers.target"):
            self.assertIn(line, timer)

    def test_reap_service_is_bounded(self) -> None:
        """K-R7: a hung run is killed, not left holding every root's flock."""
        service = (self.UNITS / "forge-tmp-reap.service").read_text()
        self.assertRegex(service, r"(?m)^TimeoutStartSec=[1-9][0-9]*min$")

    def test_install_timers_installs_tmp_reap(self) -> None:
        """AC4, in a sandboxed HOME with a recording `systemctl`: the pair is
        installed, enabled, and matched by the list-timers grep."""
        with tempfile.TemporaryDirectory(prefix="tmp-sweep-install-") as tmp:
            home = Path(tmp) / "home"
            home.mkdir()
            bin_dir = Path(tmp) / "bin"
            bin_dir.mkdir()
            calls = Path(tmp) / "calls"
            fake = bin_dir / "systemctl"
            fake.write_text(
                "#!/usr/bin/env bash\n"
                f'echo "$*" >> "{calls}"\n'
                'if [[ "$*" == *list-timers* ]]; then\n'
                f'  for t in $(grep -h "enable" "{calls}" | tr " " "\\n" | grep "\\.timer$"); do\n'
                '    echo "Mon 2026-01-01 00:00:00 UTC 1h left - - $t ${t%.timer}.service"\n'
                "  done\n"
                "fi\n")
            fake.chmod(0o755)
            env = {**os.environ, "HOME": str(home), "PATH": f"{bin_dir}:{os.environ['PATH']}"}
            result = subprocess.run(["bash", str(_TOOLS / "telemetry" / "install_timers.sh")],
                                    env=env, capture_output=True, text=True, timeout=60)
            self.assertEqual(result.returncode, 0, result.stderr)
            dest = home / ".config" / "systemd" / "user"
            for name in ("forge-tmp-reap.service", "forge-tmp-reap.timer"):
                self.assertEqual((dest / name).read_text(), (self.UNITS / name).read_text())
            enable = [line for line in calls.read_text().splitlines() if "enable --now" in line]
            self.assertEqual(len(enable), 1)
            self.assertIn("forge-tmp-reap.timer", enable[0].split())
            for name in ("forge-memory-commit.service", "forge-memory-commit.timer"):  # harmonic-forge#1786
                self.assertEqual((dest / name).read_text(), (_TOOLS / "memory" / "systemd" / name).read_text())
            self.assertIn("forge-memory-commit.timer", enable[0].split())
            self.assertIn("forge-tmp-reap.timer", result.stdout)


class RunTestsIsolation(unittest.TestCase):
    def test_run_isolates_reap_paths(self) -> None:
        """tools/run_tests.py's `_run` points both overrides under its run root,
        so `mise run check` never sweeps or logs the real paths."""
        sys.path.insert(0, str(_TOOLS))
        try:
            import run_tests
        finally:
            sys.path.remove(str(_TOOLS))
        with tempfile.TemporaryDirectory(prefix="tmp-sweep-run-") as tmp, \
                patch.dict(os.environ, {}), \
                patch.object(run_tests, "_test_files", return_value=[]), \
                contextlib.redirect_stderr(io.StringIO()):
            os.environ.pop(tmp_sweep.REAP_LOG_ENV, None)
            os.environ.pop(tmp_sweep.CLAUDE_TMP_ENV, None)
            self.assertEqual(run_tests._run(Path(tmp)), 2)
            for name in (tmp_sweep.REAP_LOG_ENV, tmp_sweep.CLAUDE_TMP_ENV):
                self.assertTrue(os.environ[name].startswith(tmp + os.sep), name)


class ContainedLeaseTests(SweepBase):
    def test_contained_tempdir_holds_lease(self) -> None:
        """P4: `contained_tempdir` holds LOCK_SH on its root for its whole life,
        so rule 2 never removes a live run's root."""
        sys.path.insert(0, str(_TOOLS))
        try:
            import run_tests
        finally:
            sys.path.remove(str(_TOOLS))
        with patch.object(tempfile, "tempdir", str(self.root)), \
                run_tests.contained_tempdir() as root:
            probe = os.open(root, os.O_RDONLY | os.O_DIRECTORY)
            try:
                with self.assertRaises(BlockingIOError):
                    fcntl.flock(probe, fcntl.LOCK_EX | fcntl.LOCK_NB)
            finally:
                os.close(probe)
            self.age(root, OLD)
            self.assertEqual(self.sweep(), [])
            self.assertTrue(root.exists())
        self.assertFalse(root.exists())


if __name__ == "__main__":
    unittest.main()
