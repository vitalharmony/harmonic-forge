#!/usr/bin/env python3
"""Guard: a test run's temp files stay inside one per-run root (harmonic-forge#1114).

Each test drives `run_tests.main()` on a small fixture suite, with a scratch
directory standing in for the real temp dir, so the guards hold whether this
file runs alone or inside the full suite (which is itself contained).
"""

from __future__ import annotations

import contextlib
import io
import json
import os
import shutil
import signal
import subprocess
import sys
import tempfile
import threading
import time
import unittest
import uuid
from pathlib import Path
from unittest import mock

TOOLS = Path(__file__).resolve().parents[1]
if str(TOOLS) not in sys.path:
    sys.path.insert(0, str(TOOLS))

import run_signals
import run_tests

PROBE = '''
import json, os, subprocess, sys, tempfile, unittest

# Module-level, like item_list_cache.py:33: runs when build_suite() imports it.
IMPORT_TMP = tempfile.gettempdir()


class Probe(unittest.TestCase):
    def test_probe(self):
        sub = subprocess.run([sys.executable, "-c", "import tempfile;print(tempfile.mkdtemp())"],
                             capture_output=True, text=True, check=True).stdout.strip()
        record = {"import_tmp": IMPORT_TMP, "inprocess": tempfile.mkdtemp(),
                  "subprocess": sub, "tmpdir_env": os.environ.get("TMPDIR"),
                  "real_tmp": os.environ.get("HF_REAL_TMPDIR"),
                  "overlap_rulings": os.environ.get("L1_POST_OVERLAP_RULINGS_DIR")}
        with open(%(out)r, "w") as f:
            json.dump(record, f)
'''

LEAKER = '''
import tempfile, unittest


class Leaker(unittest.TestCase):
    def test_leaks(self):
        tempfile.mkdtemp()
'''


@contextlib.contextmanager
def _without_env(name: str):
    """Unset `name` for the block (an enclosing contained run sets it)."""
    with mock.patch.dict(os.environ):
        os.environ.pop(name, None)
        yield


class ContainmentTests(unittest.TestCase):
    def setUp(self) -> None:
        self.work = Path(tempfile.mkdtemp(prefix="hf-1114-guard-"))
        self.addCleanup(shutil.rmtree, self.work, True)
        self.parent = self.work / "tmp"
        self.parent.mkdir()
        self.saved_real = os.environ.get(run_tests.REAL_TMPDIR_ENV)
        tag = uuid.uuid4().hex[:10]
        suite_dir = self.work / "suite" / "leaf"
        suite_dir.mkdir(parents=True)
        self.out = self.work / "probe.json"
        (suite_dir / f"test_probe_{tag}.py").write_text(PROBE % {"out": str(self.out)})
        (suite_dir / f"test_leaker_{tag}.py").write_text(LEAKER)
        self.result = self._run_main(suite_dir.parent)

    def _run_main(self, suite_root: Path) -> int:
        """Run main() with self.parent as the real temp dir; restore everything after."""
        saved_cache = tempfile.tempdir
        saved_path = list(sys.path)
        env = {name: str(self.parent) for name in run_tests.TMP_ENV_VARS}
        try:
            with mock.patch.dict(os.environ, env), \
                    _without_env(run_tests.REAL_TMPDIR_ENV), \
                    mock.patch.object(run_tests, "ROOT", suite_root), \
                    mock.patch.object(run_tests, "TEST_DIRS", ["leaf"]), \
                    contextlib.redirect_stderr(io.StringIO()), \
                    contextlib.redirect_stdout(io.StringIO()):
                tempfile.tempdir = str(self.parent)
                return run_tests.main()
        finally:
            tempfile.tempdir = saved_cache
            sys.path[:] = saved_path

    def _record(self) -> dict:
        return json.loads(self.out.read_text())

    def _assert_in_run_root(self, path: str) -> None:
        rel = Path(path).relative_to(self.parent)  # raises if outside the scratch parent
        self.assertTrue(rel.parts[0].startswith("hf-test-run-"), f"{path} is outside the per-run root")

    def test_fixture_suite_ran(self) -> None:
        self.assertEqual(self.result, 0)
        self.assertTrue(self.out.exists())

    def test_overlap_rulings_are_contained(self) -> None:
        self._assert_in_run_root(self._record()["overlap_rulings"])

    def test_inprocess_mkdtemp_is_contained(self) -> None:
        self._assert_in_run_root(self._record()["inprocess"])

    def test_subprocess_mkdtemp_is_contained(self) -> None:
        self._assert_in_run_root(self._record()["subprocess"])

    def test_import_time_gettempdir_is_contained(self) -> None:
        """The redirect precedes build_suite(): a module-level gettempdir() sees the root."""
        self._assert_in_run_root(self._record()["import_tmp"])

    def test_real_tmpdir_is_recorded_for_negative_assertions(self) -> None:
        """harmonic-forge#1114: tests can still name the real temp root."""
        self.assertEqual(self._record()["real_tmp"], str(self.parent))
        self.assertEqual(os.environ.get(run_tests.REAL_TMPDIR_ENV), self.saved_real)

    def test_main_leaves_no_toplevel_entry(self) -> None:
        self.assertEqual(sorted(os.listdir(self.parent)), [])

class HelperRestoreTests(unittest.TestCase):
    def test_contained_tempdir_restores_absent_vars(self) -> None:
        with mock.patch.dict(os.environ, {}, clear=False):
            for name in run_tests.TMP_ENV_VARS:
                os.environ.pop(name, None)
            saved = tempfile.tempdir
            with run_tests.contained_tempdir() as root:
                self.assertEqual(os.environ["TMP"], str(root))
                self.assertEqual(os.environ["TEMP"], str(root))
                self.assertEqual(tempfile.tempdir, str(root))
            for name in run_tests.TMP_ENV_VARS:
                self.assertNotIn(name, os.environ)
            self.assertEqual(tempfile.tempdir, saved)
            self.assertFalse(root.exists())

    def test_contained_tempdir_removes_root_when_body_raises(self) -> None:
        """AC2: a raising run removes its root like a passing one (harmonic-forge#1654)."""
        with mock.patch.dict(os.environ, {}, clear=False):
            saved = tempfile.tempdir
            seen = []
            with self.assertRaises(RuntimeError):
                with run_tests.contained_tempdir() as root:
                    seen.append(root)
                    (root / "f").write_text("x")
                    raise RuntimeError("body fails")
            self.assertEqual(tempfile.tempdir, saved)
            self.assertFalse(seen[0].exists())


# harmonic-forge#1654: a fixture suite whose first test blocks until signalled.
BLOCKER = '''
import pathlib, time, unittest


class Blocker(unittest.TestCase):
    def test_a_blocks(self):
        pathlib.Path(%(started)r).write_text("started")
        time.sleep(60)

    def test_b_after(self):
        pathlib.Path(%(after)r).write_text("ran")

    def test_c_after(self):
        pathlib.Path(%(after)r).write_text("ran")
'''

CHILD = '''
import sys
from pathlib import Path
sys.path.insert(0, %(tools)r)
import run_tests
run_tests.ROOT = Path(%(suite_root)r)
run_tests.TEST_DIRS = ["leaf"]
raise SystemExit(run_tests.main())
'''


# Pass-1 survivor 2: the signal arrives while discovery imports the module.
IMPORT_BLOCKER = '''
import pathlib, time, unittest

pathlib.Path(%(started)r).write_text("started")
time.sleep(60)


class Never(unittest.TestCase):
    def test_never(self):
        pathlib.Path(%(after)r).write_text("ran")
'''

# Reforge (c): a test that swallows BaseException must not let the suite run on.
SWALLOWER = '''
import pathlib, time, unittest


class Swallow(unittest.TestCase):
    def test_a_swallows(self):
        pathlib.Path(%(started)r).write_text("started")
        try:
            time.sleep(60)
        except BaseException:
            pass

    def test_b_after(self):
        pathlib.Path(%(after)r).write_text("ran")
'''

# Reforge (a): a root big enough that a second signal lands mid-cleanup.
SLOW_CLEANUP = '''
import os, pathlib, tempfile, time, unittest


class Slow(unittest.TestCase):
    def test_a_fills_root_then_blocks(self):
        root = tempfile.gettempdir()
        for d in range(200):
            sub = os.path.join(root, "d" + str(d))
            os.mkdir(sub)
            for n in range(100):
                open(os.path.join(sub, str(n)), "w").close()
        pathlib.Path(%(root_file)r).write_text(root)
        pathlib.Path(%(started)r).write_text("started")
        time.sleep(60)

    def test_b_after(self):
        pathlib.Path(%(after)r).write_text("ran")
'''

# Reforge (b): a forked child inherits the handler; signalling it must not
# remove the parent's live root.
FORKER = '''
import json, os, pathlib, tempfile, time, unittest


class Fork(unittest.TestCase):
    def test_a_forked_child_is_signalled(self):
        pid = os.fork()
        if pid == 0:
            time.sleep(60)
            os._exit(0)
        pathlib.Path(%(child_pid)r).write_text(str(pid))
        _, status = os.waitpid(pid, 0)
        pathlib.Path(%(result)r).write_text(json.dumps({
            "term_signal": os.WTERMSIG(status) if os.WIFSIGNALED(status) else None,
            "root_exists": os.path.isdir(tempfile.gettempdir())}))
'''


class SignalCleanupTests(unittest.TestCase):
    """harmonic-forge#1654: SIGTERM/SIGHUP mid-test stop the run and remove its root."""

    def setUp(self) -> None:
        self.work = Path(tempfile.mkdtemp(prefix="hf-1654-guard-"))
        self.addCleanup(shutil.rmtree, self.work, True)
        self.parent = self.work / "tmp"
        self.parent.mkdir()
        self.started = self.work / "started"
        self.after = self.work / "after"
        self.leaf = self.work / "suite" / "leaf"
        self.leaf.mkdir(parents=True)
        self._write_fixture(BLOCKER)
        self.child = self.work / "child.py"
        self.child.write_text(CHILD % {"tools": str(TOOLS), "suite_root": str(self.leaf.parent)})

    def _write_fixture(self, source: str) -> None:
        for old in self.leaf.glob("test_*.py"):
            old.unlink()
        names = ("started", "after", "root_file", "child_pid", "result")
        (self.leaf / f"test_blocker_{uuid.uuid4().hex[:10]}.py").write_text(
            source % {name: str(self.work / name) for name in names})

    def _log(self) -> str:
        return (self.work / "child.log").read_text()

    def _wait_for(self, proc: subprocess.Popen, path: Path) -> None:
        deadline = time.monotonic() + 30
        while not path.exists():
            if proc.poll() is not None or time.monotonic() > deadline:
                self.fail(f"{path.name} never appeared: " + self._log())
            time.sleep(0.05)

    def _run_child(self, act) -> int:
        """Start the contained run, call `act(proc)` once the fixture started, return its exit."""
        env = dict(os.environ, **{name: str(self.parent) for name in run_tests.TMP_ENV_VARS})
        env.pop(run_tests.REAL_TMPDIR_ENV, None)
        with open(self.work / "child.log", "w") as log:
            proc = subprocess.Popen([sys.executable, str(self.child)], env=env,
                                    stdout=log, stderr=subprocess.STDOUT)
            self.addCleanup(proc.kill)
            act(proc)
            try:
                return proc.wait(timeout=30)
            except subprocess.TimeoutExpired:
                self.fail("the run did not end within 30 s: " + self._log())

    def _signal_mid_test(self, signum: int) -> int:
        def act(proc: subprocess.Popen) -> None:
            self._wait_for(proc, self.started)
            proc.send_signal(signum)
        return self._run_child(act)

    def _roots(self) -> list:
        return [p for p in os.listdir(self.parent) if p.startswith("hf-test-run-")]

    def _assert_stopped_clean(self, signum: int) -> None:
        code = self._signal_mid_test(signum)
        self.assertEqual(code, 128 + signum, self._log())
        self.assertFalse(self.after.exists(), "tests queued after the signalled one still ran")
        self.assertEqual(self._roots(), [])

    def test_sigterm_removes_root(self) -> None:
        self._assert_stopped_clean(signal.SIGTERM)

    def test_sighup_removes_root(self) -> None:
        self._assert_stopped_clean(signal.SIGHUP)

    def test_signal_during_discovery_exits_128_plus_signum(self) -> None:
        """Pass-1 survivor 2: discovery's bare except must not turn the signal into exit 2."""
        self._write_fixture(IMPORT_BLOCKER)
        code = self._signal_mid_test(signal.SIGTERM)
        self.assertEqual(code, 128 + signal.SIGTERM, self._log())
        self.assertNotIn("not collected", self._log())
        self.assertEqual(self._roots(), [])

    def test_signal_a_test_swallows_stops_the_suite(self) -> None:
        """Reforge (c): nothing is raised, so a test catching BaseException cannot run the suite on."""
        self._write_fixture(SWALLOWER)
        self._assert_stopped_clean(signal.SIGTERM)

    def test_second_signal_mid_cleanup_is_ignored(self) -> None:
        """Reforge (a): a repeat signal does not interrupt the first one's cleanup.

        SIGHUP starts the cleanup; SIGTERM lands once the root is visibly
        shrinking. The run must end with the first signal's status and no root.
        """
        self._write_fixture(SLOW_CLEANUP)

        def act(proc: subprocess.Popen) -> None:
            self._wait_for(proc, self.started)
            root = (self.work / "root_file").read_text()
            full = len(os.listdir(root))
            proc.send_signal(signal.SIGHUP)
            deadline = time.monotonic() + 10
            while True:
                try:
                    if len(os.listdir(root)) < full:
                        break
                except FileNotFoundError:
                    self.fail("the cleanup finished before the second signal could land")
                if time.monotonic() > deadline:
                    self.fail("the cleanup never started: " + self._log())
            proc.send_signal(signal.SIGTERM)

        code = self._run_child(act)
        self.assertEqual(code, 128 + signal.SIGHUP, self._log())
        self.assertFalse(self.after.exists(), "tests queued after the signalled one still ran")
        self.assertEqual(self._roots(), [])

    def test_forked_child_signal_keeps_parent_root(self) -> None:
        """Reforge (b): a forked child dies of SIGTERM; the parent's live root stays."""
        self._write_fixture(FORKER)

        def act(proc: subprocess.Popen) -> None:
            self._wait_for(proc, self.work / "child_pid")
            os.kill(int((self.work / "child_pid").read_text()), signal.SIGTERM)

        code = self._run_child(act)
        self.assertEqual(code, 0, self._log())
        result = json.loads((self.work / "result").read_text())
        self.assertEqual(result, {"term_signal": signal.SIGTERM, "root_exists": True})
        self.assertEqual(self._roots(), [])


def _isolate_signal_state(test: unittest.TestCase) -> None:
    """Run as the outermost contained run, even inside the contained full suite."""
    for signum in run_signals.SIGNALS:
        previous = signal.getsignal(signum)
        if previous is not None:
            test.addCleanup(signal.signal, signum, previous)
        signal.signal(signum, signal.SIG_DFL)


def _ours(handler) -> bool:
    return bool(getattr(handler, run_signals._OURS, False))


class SignalHandlerRestoreTests(unittest.TestCase):
    def setUp(self) -> None:
        _isolate_signal_state(self)

    def test_inherited_sig_ign_is_left_alone(self) -> None:
        """Pass-1 survivor 1: a nohup run keeps ignoring SIGHUP; SIGTERM still stops it."""
        signal.signal(signal.SIGHUP, signal.SIG_IGN)
        with run_tests.contained_tempdir():
            self.assertIs(signal.getsignal(signal.SIGHUP), signal.SIG_IGN)
            self.assertTrue(_ours(signal.getsignal(signal.SIGTERM)))
        self.assertIs(signal.getsignal(signal.SIGHUP), signal.SIG_IGN)

    def test_children_are_gone_before_the_root_is_removed(self) -> None:
        """harmonic-forge#2260: a child still alive then writes the root back, or outlives the run."""
        alive: list[bool] = []
        with run_tests.contained_tempdir():
            child = subprocess.Popen([sys.executable, "-c", "import time; time.sleep(600)"])
            self.addCleanup(child.wait)
            self.addCleanup(child.kill)
            handler = signal.getsignal(signal.SIGTERM)
            with mock.patch.object(run_signals.os, "_exit"), mock.patch.object(
                    run_signals.shutil, "rmtree",
                    lambda *_a, **_k: alive.append(Path(f"/proc/{child.pid}").exists())):
                handler(signal.SIGTERM, None)
        self.assertEqual(alive, [False])

    def test_previous_handler_restored(self) -> None:
        """harmonic-forge#1654: on exit, whatever was installed before is back."""
        def sentinel(signum, frame):  # pragma: no cover - never delivered
            raise AssertionError("sentinel delivered")

        for signum in run_signals.SIGNALS:
            signal.signal(signum, sentinel)
        with run_tests.contained_tempdir():
            for signum in run_signals.SIGNALS:
                self.assertIsNot(signal.getsignal(signum), sentinel)
        for signum in run_signals.SIGNALS:
            self.assertIs(signal.getsignal(signum), sentinel)

    def test_off_main_thread_skips_install(self) -> None:
        """signal.signal() raises off the main thread; the run must not."""
        errors: list = []

        def body() -> None:
            try:
                with run_tests.contained_tempdir():
                    pass
            except Exception as exc:  # reported below
                errors.append(exc)

        thread = threading.Thread(target=body)
        thread.start()
        thread.join()
        self.assertEqual(errors, [])

    def test_partial_install_is_undone(self) -> None:
        """A SIGINT between the two installs must not leave a stale `_stop` behind."""
        real = signal.signal

        def interrupted(signum, handler):
            if signum == signal.SIGHUP and _ours(handler):
                raise KeyboardInterrupt  # lands after SIGTERM's handler is in, before SIGHUP's
            return real(signum, handler)

        with mock.patch.object(signal, "signal", interrupted):
            with self.assertRaises(KeyboardInterrupt):
                with run_tests.contained_tempdir():
                    self.fail("the body must not run after an interrupted install")
        for signum in run_signals.SIGNALS:
            self.assertIs(signal.getsignal(signum), signal.SIG_DFL, signum)

    def test_raising_cleanup_step_still_restores_handlers(self) -> None:
        """Sticky-wicket pass 2 (F2): a step in the exit that raises (the lease
        close, here) must not leave `_stop` behind for a later run to take for
        an outer owner; the next contained run installs its own."""
        real_close = os.close

        def close_then_fail(fd: int) -> None:
            real_close(fd)
            raise OSError(9, "Bad file descriptor")

        with mock.patch.object(run_tests.os, "close", close_then_fail):
            with self.assertRaises(OSError):
                with run_tests.contained_tempdir():
                    pass
        for signum in run_signals.SIGNALS:
            self.assertIs(signal.getsignal(signum), signal.SIG_DFL, signum)
        with run_tests.contained_tempdir():
            for signum in run_signals.SIGNALS:
                self.assertTrue(_ours(signal.getsignal(signum)), signum)

    def test_handler_exits_even_when_removal_raises(self) -> None:
        """Sticky-wicket pass 2 (XF3): an error escaping the removal must not
        return from the handler with both signals left ignored."""
        exits: list = []
        with run_tests.contained_tempdir():
            handler = signal.getsignal(signal.SIGTERM)
            with mock.patch.object(run_signals.shutil, "rmtree", side_effect=RuntimeError("denied")), \
                    mock.patch.object(run_signals.os, "_exit", exits.append):
                with self.assertRaises(RuntimeError):
                    handler(signal.SIGTERM, None)
        self.assertEqual(exits, [128 + signal.SIGTERM])

    def test_nested_run_leaves_outer_handler(self) -> None:
        """Reforge (d): a nested contained run neither replaces nor restores the outer handler."""
        work = Path(tempfile.mkdtemp(prefix="hf-1654-nested-"))
        self.addCleanup(shutil.rmtree, work, True)
        with mock.patch.dict(os.environ), mock.patch.object(tempfile, "tempdir", str(work)):
            with run_tests.contained_tempdir() as outer:
                handlers = {s: signal.getsignal(s) for s in run_signals.SIGNALS}
                self.assertTrue(all(_ours(h) for h in handlers.values()))
                with run_tests.contained_tempdir() as inner:
                    self.assertEqual(inner.parent, outer, "the nested root must sit inside the outer one")
                    self.assertEqual({s: signal.getsignal(s) for s in run_signals.SIGNALS}, handlers)
                self.assertEqual({s: signal.getsignal(s) for s in run_signals.SIGNALS}, handlers)
        self.assertEqual(os.listdir(work), [])


class PrecloseSkillTextTests(unittest.TestCase):
    """harmonic-forge#1654 AC3: review working copies have one place and an end."""

    def test_step_one_names_kill_check_and_wc_dir(self) -> None:
        text = (TOOLS.parent / "skills" / "preclose-check" / "SKILL.md").read_text()
        step = " ".join(text.split("1. **Commit the work first.**", 1)[1].split("\n2. ", 1)[0].split())
        self.assertIn("Kill checks run only through `mise run kill-check`", step)
        self.assertIn("`<scratchpad>/wc-<KEY>/`", step)
        self.assertIn("removed after that pass's `--complete`", step)
        self.assertIn("worktree remove --force", step)
        self.assertIn("worktree prune", step)


if __name__ == "__main__":
    unittest.main()
