"""The parallel run of the suite (harmonic-forge#2260).

Each fixture is a copy of the runner beside a small suite of its own, on disk: a child process
does not see a patched `run_tests.ROOT`, so patching it here would send the children to the
real suite."""

from __future__ import annotations

import contextlib
import os
import shutil
import signal
import subprocess
import sys
import tempfile
import time
import unittest
from pathlib import Path
from unittest import mock

TOOLS = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(TOOLS))
import parallel_tests  # noqa: E402

PASSES = "import unittest\nclass T(unittest.TestCase):\n    def test_a(self): pass\n    def test_b(self): pass\n"
READS_ARGV = "import sys, unittest\nclass T(unittest.TestCase):\n    def test_argv(self): self.assertEqual(sys.argv[1:], [])\n"
FAILS = "import unittest\nclass T(unittest.TestCase):\n    def test_a(self): self.fail('planted')\n"
PRINTS_A_COUNT = ("import unittest\nclass T(unittest.TestCase):\n"
                  "    def test_a(self): print('\\nRan 40 tests in 0.1s')\n")

DIES = "import os, unittest\nclass T(unittest.TestCase):\n    def test_a(self): os.kill(os.getpid(), 9)\n"
FIXTURE_FAILS = ("import unittest\nclass T(unittest.TestCase):\n    @classmethod\n"
                 "    def setUpClass(cls): raise RuntimeError('planted fixture')\n    def test_a(self): pass\n")
LEAVES_A_FILE = ("import pathlib, unittest\nclass T(unittest.TestCase):\n"
                 "    def test_a(self): pathlib.Path(%r).write_text('left')\n")
#: Passes only when four files are running together.
MEETS_THREE_OTHERS = """import os, pathlib, time, unittest
class T(unittest.TestCase):
    def test_a(self):
        met = pathlib.Path(%r)
        (met / str(os.getpid())).touch()
        limit = time.monotonic() + 30
        while len(list(met.iterdir())) < 4 and time.monotonic() < limit:
            time.sleep(0.01)
        self.assertEqual(len(list(met.iterdir())), 4)
"""
#: `sitecustomize`: holds a child before its first line, where only its parent can stop it.
HOLDS_CHILDREN = """import os, pathlib, sys, time
if "--only" in sys.orig_argv:
    (pathlib.Path(%r) / str(os.getpid())).touch()
    time.sleep(600)
"""

#: Holds a folder in the home cache until it is stopped. It can ignore SIGINT, set in the test
#: because discovery imports this file in the runner too.
HOLDS_A_CACHE_FOLDER = """import os, pathlib, signal, tempfile, time, unittest
class T(unittest.TestCase):
    def test_a(self):
        if %r:
            signal.signal(signal.SIGINT, signal.SIG_IGN)
        with tempfile.TemporaryDirectory(dir=pathlib.Path(os.environ["HOME"], ".cache")):
            (pathlib.Path(%r) / str(os.getpid())).touch()
            time.sleep(60)
"""

#: Stands in for `run_tests.py` as the child: it writes the count that `COUNTS` gives its module.
STUB_CHILD = """import os, sys
module, path = sys.argv[2], sys.argv[4]
said = dict(item.split("=") for item in os.environ["COUNTS"].split(","))[module]
if said != "none":
    open(path, "w").write(said)
"""


class RunnerCopy(unittest.TestCase):
    """The real runner, started as a command over a fixture suite."""

    @classmethod
    def setUpClass(cls) -> None:
        cls.work = Path(tempfile.mkdtemp())
        cls.addClassCleanup(shutil.rmtree, cls.work, True)
        cls.tools = cls.work / "repo" / "tools"
        # Without the real tests: the runner's own setup imports modules from several folders.
        shutil.copytree(TOOLS, cls.tools, symlinks=True,
                        ignore=shutil.ignore_patterns("test_*.py", "__pycache__"))
        (cls.tools / "rules" / "nested").mkdir()
        (cls.tools / "rules" / "nested" / "__init__.py").write_text("")
        cls.scratch = cls.work / "tmp"
        cls.scratch.mkdir()

    def setUp(self) -> None:
        self.write("test_one.py", PASSES)

    def write(self, name: str, text: str) -> None:
        path = self.tools / "rules" / name
        path.write_text(text)
        self.addCleanup(path.unlink)

    def folder(self, name: str) -> Path:
        path = self.work / name
        path.mkdir()
        self.addCleanup(shutil.rmtree, path, True)
        return path

    def env(self, **extra: str) -> dict[str, str]:
        return {"PATH": os.environ["PATH"], "HOME": str(self.work), "TMPDIR": str(self.scratch),
                "PYTHONDONTWRITEBYTECODE": "1", **extra}

    def start(self, *args: str) -> subprocess.CompletedProcess[str]:
        return subprocess.run([sys.executable, str(self.tools / "run_tests.py"), *args], env=self.env(),
                              cwd=self.work, capture_output=True, text=True, timeout=120)

    def test_the_default_starts_one_process_per_file_and_counts_every_test(self) -> None:
        self.write("test_two.py", PASSES)
        done = self.start()
        self.assertEqual(done.returncode, 0, done.stderr + done.stdout)
        self.assertIn("[test] OK — 4 tests across 2 files", done.stdout)
        self.assertEqual(done.stdout.count("Ran 2 tests in"), 2)
        self.assertIn("[test] test_one: ", done.stdout)
        self.assertEqual(list(self.scratch.iterdir()), [])

    def test_a_subfolder_is_visited(self) -> None:
        self.write("nested/test_deep.py", PASSES)
        done = self.start()
        self.assertEqual(done.returncode, 0, done.stderr + done.stdout)
        self.assertIn("[test] nested.test_deep: ", done.stdout)
        self.assertIn("[test] OK — 4 tests", done.stdout)

    def test_one_by_one_starts_no_child(self) -> None:
        self.write("test_two.py", PASSES)
        done = self.start("--one-by-one")
        self.assertEqual(done.returncode, 0, done.stderr + done.stdout)
        self.assertIn("Ran 4 tests in", done.stderr)
        self.assertNotIn("[test] test_one: ", done.stdout)

    def test_no_argument_is_left_for_a_test_to_read(self) -> None:
        self.write("test_argv.py", READS_ARGV)
        for args in ((), ("--one-by-one",)):
            with self.subTest(args=args):
                done = self.start(*args)
                self.assertEqual(done.returncode, 0, done.stderr + done.stdout)

    def test_a_failing_test_fails_the_run_and_is_named(self) -> None:
        self.write("test_bad.py", FAILS)
        done = self.start()
        self.assertEqual(done.returncode, 1)
        self.assertIn("planted", done.stdout)
        self.assertIn("test_bad exited 1", done.stderr)

    def test_a_nested_file_that_does_not_import_fails_the_run(self) -> None:
        self.write("nested/test_broken.py", "raise RuntimeError('planted import')\n")
        done = self.start()
        self.assertEqual(done.returncode, 2)  # it died before it could count
        self.assertIn("planted import", done.stdout)

    def test_a_count_a_test_prints_is_not_counted(self) -> None:
        self.write("test_prints.py", PRINTS_A_COUNT)
        done = self.start()
        self.assertEqual(done.returncode, 0, done.stderr + done.stdout)
        self.assertIn("[test] OK — 3 tests", done.stdout)

    def test_four_files_run_together(self) -> None:
        met = self.folder("met")
        (self.tools / "rules" / "test_one.py").write_text(MEETS_THREE_OTHERS % str(met))
        for name in ("test_two.py", "test_three.py", "test_four.py"):
            self.write(name, MEETS_THREE_OTHERS % str(met))
        done = self.start()
        self.assertEqual(done.returncode, 0, done.stderr + done.stdout)

    def test_a_killed_file_is_a_broken_run_beside_an_ordinary_failure(self) -> None:
        """`te_run.py` reads exit 1 as failing tests it can compare with the base run's."""
        self.write("test_bad.py", FAILS)
        self.write("test_dies.py", DIES)
        done = self.start()
        self.assertEqual(done.returncode, 2, done.stderr + done.stdout)
        self.assertIn("test_dies exited -9", done.stderr)

    def test_a_class_fixture_that_fails_is_an_ordinary_failure(self) -> None:
        self.write("test_fixture.py", FIXTURE_FAILS)
        done = self.start()
        self.assertEqual(done.returncode, 1, done.stderr + done.stdout)
        self.assertIn("planted fixture", done.stdout)

    def test_a_file_left_in_the_checkout_fails_the_run(self) -> None:
        repo = self.tools.parent
        subprocess.run(["git", "init", "-q", str(repo)], check=True, capture_output=True, env=self.env())
        self.addCleanup(shutil.rmtree, repo / ".git", True)
        left = repo / "left-behind.txt"
        self.addCleanup(left.unlink, True)
        self.write("test_leaves.py", LEAVES_A_FILE % str(left))
        done = self.start()
        self.assertEqual(done.returncode, 1, done.stderr + done.stdout)
        self.assertIn("left-behind.txt", done.stderr)

    def test_a_stopped_run_leaves_no_child_and_no_folder(self) -> None:
        self.write("test_two.py", PASSES)
        held, site = self.folder("held"), self.folder("site")
        (site / "sitecustomize.py").write_text(HOLDS_CHILDREN % str(held))
        runner = subprocess.Popen([sys.executable, str(self.tools / "run_tests.py")], cwd=self.work,
                                  env=self.env(PYTHONPATH=str(site)), stdout=subprocess.DEVNULL,
                                  stderr=subprocess.DEVNULL)
        self.addCleanup(runner.wait)
        self.addCleanup(runner.kill)
        limit = time.monotonic() + 60
        while len(list(held.iterdir())) < 2 and time.monotonic() < limit:
            time.sleep(0.01)
        children = [int(path.name) for path in held.iterdir()]
        self.assertEqual(len(children), 2)
        runner.send_signal(signal.SIGTERM)
        self.assertEqual(runner.wait(60), 128 + signal.SIGTERM)
        alive = [pid for pid in children if Path(f"/proc/{pid}").exists()]
        for pid in alive:
            with contextlib.suppress(ProcessLookupError):
                os.kill(pid, signal.SIGKILL)
        self.assertEqual(alive, [])
        self.assertEqual(list(self.scratch.iterdir()), [])

    def interrupt(self, ignored: bool) -> tuple[int, list[int], list[Path]]:
        """Ctrl-C on a run of one held test file: its exit, the children alive, the cache's content."""
        cache, held = self.folder(".cache"), self.folder("held")
        (self.tools / "rules" / "test_one.py").write_text(HOLDS_A_CACHE_FOLDER % (ignored, str(held)))
        # Its own session, so the group's signal cannot reach this suite. A suite started in the
        # background can hand down SIGINT as ignored, so the default is put back.
        runner = subprocess.Popen(
            [sys.executable, str(self.tools / "run_tests.py")], cwd=self.work, env=self.env(),
            stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, start_new_session=True,
            preexec_fn=lambda: signal.signal(signal.SIGINT, signal.SIG_DFL))
        self.addCleanup(runner.wait)
        self.addCleanup(runner.kill)
        limit = time.monotonic() + 60
        while not list(held.iterdir()) and time.monotonic() < limit:
            time.sleep(0.01)
        children = [int(path.name) for path in held.iterdir()]
        self.assertEqual(len(children), 1)
        os.killpg(runner.pid, signal.SIGINT)
        code = runner.wait(20)  # less than the fixture sleeps
        alive = [pid for pid in children if Path(f"/proc/{pid}").exists()]
        for pid in alive:
            with contextlib.suppress(ProcessLookupError):
                os.kill(pid, signal.SIGKILL)
        return code, alive, list(cache.iterdir())

    def test_ctrl_c_lets_the_children_clean_up(self) -> None:
        self.assertEqual(self.interrupt(ignored=False), (-signal.SIGINT, [], []))
        self.assertEqual(list(self.scratch.iterdir()), [])

    def test_ctrl_c_ends_a_child_that_ignores_it(self) -> None:
        code, alive, _left = self.interrupt(ignored=True)
        self.assertEqual((code, alive), (-signal.SIGINT, []))

    def test_only_needs_a_count_file(self) -> None:
        done = self.start("--only", "test_one")
        self.assertEqual(done.returncode, 2)
        self.assertIn("--only and --count-file go together", done.stderr)


class Counts(unittest.TestCase):
    """`run()` against a stand-in child whose count the test sets."""

    def setUp(self) -> None:
        self.root = Path(tempfile.mkdtemp())
        self.addCleanup(shutil.rmtree, self.root, True)
        self.child = self.root / "child.py"
        self.child.write_text(STUB_CHILD)

    def run_with(self, counts: str) -> tuple[int, int, str]:
        """Two modules, `m1` and `m2`, in which discovery found two tests each."""
        suite = unittest.TestSuite()
        for name in ("m1", "m2"):
            case = type("T", (unittest.TestCase,), {
                "test_a": lambda self: None, "test_b": lambda self: None, "__module__": name})
            suite.addTests([case("test_a"), case("test_b")])
        err = tempfile.TemporaryFile("w+")
        self.addCleanup(err.close)
        with mock.patch.dict(os.environ, {"COUNTS": counts}), \
                mock.patch.object(sys, "stderr", err), mock.patch.object(sys, "stdout", err):
            code, total = parallel_tests.run(self.child, suite, self.root, 2)
        err.seek(0)
        return code, total, err.read()

    def test_matching_counts_pass(self) -> None:
        self.assertEqual(self.run_with("m1=2,m2=2")[:2], (0, 4))

    def test_a_module_that_is_never_started_fails_the_run(self) -> None:
        with mock.patch.object(parallel_tests, "ordered", lambda modules: modules[1:]):
            code, total, said = self.run_with("m1=2,m2=2")
        self.assertEqual((code, total), (2, 2))
        self.assertIn("2 tests ran, and discovery found 4", said)

    def test_a_short_module_fails_even_when_the_total_matches(self) -> None:
        code, total, said = self.run_with("m1=1,m2=3")
        self.assertEqual((code, total), (2, 4))
        self.assertIn("m1 ran 1 tests, and discovery found 2", said)

    def test_an_error_in_the_runner_is_a_broken_run(self) -> None:
        """`te_run.py` reads exit 1 as failing tests, and would keep half a base run as whole."""
        real, started = subprocess.Popen, []

        def second_start_fails(*args, **kwargs):
            if started:
                raise BlockingIOError("planted: no more processes")
            started.append(real(*args, **kwargs))
            return started[0]

        with mock.patch.object(parallel_tests.subprocess, "Popen", second_start_fails):
            code, _total, said = self.run_with("m1=2,m2=2")
        self.assertEqual(code, 2, said)
        self.assertIn("planted: no more processes", said)
        self.assertIsNotNone(started[0].returncode)  # killed and reaped, not left running

        with mock.patch.object(parallel_tests.Child, "show", side_effect=OSError("planted: disk")):
            code, _total, said = self.run_with("m1=2,m2=2")
        self.assertEqual(code, 2, said)

    def test_a_missing_count_fails_the_run(self) -> None:
        code, _total, said = self.run_with("m1=none,m2=2")
        self.assertEqual(code, 2)
        self.assertIn("m1 left no test count", said)

    def test_no_more_than_four_files_run_at_once(self) -> None:
        """Each stand-in ends on its third look, so a run with no limit starts all nine first."""
        running: set[object] = set()
        most = 0

        class Fake:
            def __init__(self, _runner: Path, module: str, _folder: Path) -> None:
                nonlocal most
                self.module, self.process, self.returncode, self.looks = module, self, 0, 0
                running.add(self)
                most = max(most, len(running))

            def poll(self) -> int | None:
                self.looks += 1
                if self.looks < 3:
                    return None
                running.discard(self)
                return 0

            def show(self) -> None: pass
            def ran(self) -> int: return 1
            def problems(self, _expected: int) -> list[str]: return []
            def broke(self, _expected: int) -> bool: return False

        suite = unittest.TestSuite()
        for number in range(9):
            suite.addTest(type("T", (unittest.TestCase,), {
                "test_a": lambda self: None, "__module__": f"m{number}"})("test_a"))
        with mock.patch.object(parallel_tests, "Child", Fake):
            self.assertEqual(parallel_tests.run(self.child, suite, self.root), (0, 9))
        self.assertEqual(most, 4)


if __name__ == "__main__":
    unittest.main()
