"""harmonic-forge#1600 and #1653: the temp reaper removes only the current
user's stale trees under its four rules, keeps anything with a recent entry,
another owner, a symlink, another device or a non-session shape, logs each run
with the top 10 inode consumers under a lock and a 500-line cap, and is
installed as an hourly user timer. Every path here is a scratch dir: no test
touches the real temp roots or log."""
from __future__ import annotations

import contextlib
import errno
import fcntl
import io
import json
import os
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
import tmp_sweep  # noqa: E402

OLD = 3 * 60 * 60
DAY_OLD = 25 * 60 * 60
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
        self.now = time.time()
        self.uid = os.getuid()
        env = {tmp_sweep.REAL_TMPDIR_ENV: str(self.root),
               tmp_sweep.CLAUDE_TMP_ENV: str(self.claude_root),
               tmp_sweep.REAP_LOG_ENV: str(self.log)}
        patcher = patch.dict(os.environ, env)
        patcher.start()
        self.addCleanup(patcher.stop)
        os.environ.pop(tmp_sweep.SOURCE_ENV, None)

    def age(self, path: Path, age: int) -> None:
        """Set every entry under `path`, and `path` itself, to `age` seconds old."""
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
        with contextlib.redirect_stdout(out):
            self.assertEqual(tmp_sweep.main(list(argv)), 0)
        return out.getvalue()

    def log_lines(self) -> list[dict]:
        return [json.loads(line) for line in self.log.read_text().splitlines()]


class RuleTests(SweepBase):
    def test_stale_mkdtemp_dir_removed(self) -> None:
        stale = self.entry("tmpab_9cdef")
        self.assertEqual(self.matches(), [tmp_sweep.Match("mkdtemp", stale)])
        self.assertEqual(tmp_sweep.sweep([self.root], self.now, self.uid, False),
                         [tmp_sweep.Match("mkdtemp", stale)])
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
        tmp_sweep.sweep([self.root], self.now, self.uid, False)
        for path in (*kept, holder, nested):
            self.assertTrue(path.exists(), path)

    def test_stale_hf_test_run_root_removed(self) -> None:
        stale = self.entry("hf-test-run-abc123")
        fresh = self.entry("hf-test-run-fresh1", age=60)
        self.assertEqual(self.matches(), [tmp_sweep.Match("hf-test-run", stale)])
        tmp_sweep.sweep([self.root], self.now, self.uid, False)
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
        tmp_sweep.sweep([self.root], self.now, self.uid, False)
        self.assertFalse(stale.exists())

    def test_stale_pytest_cache_removed_only_for_this_user(self) -> None:
        user = tmp_sweep._user_name(self.uid)
        stale = self.entry(f"pytest-of-{user}")
        other = self.entry(f"pytest-of-{user}x")
        self.assertEqual(self.matches(), [tmp_sweep.Match("regenerable-cache", stale)])
        tmp_sweep.sweep([self.root], self.now, self.uid, False)
        self.assertFalse(stale.exists())
        self.assertTrue(other.exists())

    def test_stale_claude_session_removed_under_both_roots(self) -> None:
        in_tmp = self.session(self.root)
        in_cache = self.session(self.claude_root, sid=OTHER_SESSION_ID)
        roots = [self.root, self.claude_root]
        self.assertEqual(self.matches(roots), [tmp_sweep.Match("claude-session", in_tmp),
                                               tmp_sweep.Match("claude-session", in_cache)])
        tmp_sweep.sweep(roots, self.now, self.uid, False)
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
        tmp_sweep.sweep([self.root, self.claude_root], self.now, self.uid, False)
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
        tmp_sweep.sweep([self.root], self.now, self.uid, False)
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
        tmp_sweep.sweep([self.root], self.now, self.uid, False)
        for path in paths:
            self.assertTrue((path / "a" / "b" / "recent.txt").exists(), path)

    def test_recent_dir_mtime_alone_keeps_the_tree(self) -> None:
        stale = self.entry("tmpab_9cdef")
        os.utime(stale, (self.now - 60, self.now - 60))
        self.assertEqual(self.matches(), [])

    def test_other_users_dir_kept(self) -> None:
        paths = self.stale_set()
        self.assertEqual(tmp_sweep.sweep([self.root], self.now, self.uid + 1, False), [])
        for path in paths:
            self.assertTrue(path.exists(), path)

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
        tmp_sweep.sweep([self.root], self.now, self.uid, False)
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
            self.assertEqual(tmp_sweep.sweep([self.root], self.now, self.uid, False), [])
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

    def locked_stale(self, name: str) -> Path:
        """A stale match holding a mode-000 subdir with a file, as a test killed
        between its chmod and its restore leaves behind."""
        stale = self.entry(name)
        locked = stale / "locked"
        locked.mkdir()
        (locked / "state.json").write_text("{}")
        self.age(stale, OLD)
        locked.chmod(0)
        self.addCleanup(lambda: locked.chmod(0o700) if locked.exists() else None)
        return stale

    def test_mode_000_subdir_is_repaired_and_removed(self) -> None:
        """#1600 round-1 survivor 1: permissions are repaired before removal."""
        stale = self.locked_stale("tmplocked01")
        self.assertEqual([m.path for m in tmp_sweep.sweep([self.root], self.now, self.uid, False)],
                         [stale])
        self.assertFalse(stale.exists())

    def test_an_unremovable_dir_is_not_counted(self) -> None:
        """#1600 round-1 survivor 1: when repair is impossible the dir stays, the
        count is 0, and the CLI prints nothing."""
        stale = self.locked_stale("tmplocked02")
        with patch.object(Path, "chmod", side_effect=PermissionError(errno.EPERM, "denied")):
            self.assertEqual(tmp_sweep.sweep([self.root], self.now, self.uid, False), [])
            self.assertEqual(self.run_main(), "")
        self.assertTrue(stale.exists())

    def test_missing_root_is_silent(self) -> None:
        self.assertEqual(tmp_sweep.sweep([self.root / "absent"], self.now, self.uid, False), [])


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
        self.assertEqual(sorted(first), ["removed", "roots", "source", "top", "ts"])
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
        self.run_main()
        top = self.log_lines()[-1]["top"]
        self.assertEqual(len(top), 10)
        self.assertEqual([count for _, count in top], sorted((c for _, c in top), reverse=True))
        self.assertEqual(top[0][0], str(self.root / f"claude-{self.uid}"))
        self.assertEqual(top[0][1], 1 + 1 + 33)  # claude-<uid>, the project, the session tree.
        self.assertEqual(top[1], [str(session), 33])
        self.assertEqual(top[2], [str(self.root / "keep11"), 12])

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
            "sys.exit(tmp_sweep.main([]))\n"
        )
        result = subprocess.run([sys.executable, "-I", "-c", code], env=dict(os.environ),
                                capture_output=True, text=True, timeout=60)
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(result.stdout, "tmp-sweep: removed 1\n")
        self.assertEqual(result.stderr, "")
        self.assertFalse(stale.exists())
        self.assertEqual(len(self.log.read_text().splitlines()), tmp_sweep.LOG_MAX_LINES)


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


if __name__ == "__main__":
    unittest.main()
