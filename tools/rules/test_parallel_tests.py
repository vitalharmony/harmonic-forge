"""The parallel run of the suite (harmonic-forge#2260).

Each fixture is a copy of the runner beside a small suite of its own, on disk: a child process
does not see a patched `run_tests.ROOT`, so patching it here would send the children to the
real suite."""

from __future__ import annotations

import os
import shutil
import subprocess
import sys
import tempfile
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

    def start(self, *args: str) -> subprocess.CompletedProcess[str]:
        env = {"PATH": os.environ["PATH"], "HOME": str(self.work), "TMPDIR": str(self.scratch),
               "PYTHONDONTWRITEBYTECODE": "1"}
        return subprocess.run([sys.executable, str(self.tools / "run_tests.py"), *args], env=env,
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
        self.assertEqual(done.returncode, 1)
        self.assertIn("planted import", done.stdout)

    def test_a_count_a_test_prints_is_not_counted(self) -> None:
        self.write("test_prints.py", PRINTS_A_COUNT)
        done = self.start()
        self.assertEqual(done.returncode, 0, done.stderr + done.stdout)
        self.assertIn("[test] OK — 3 tests", done.stdout)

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

    def run_with(self, counts: str) -> tuple[bool, int, str]:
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
            passed, total = parallel_tests.run(self.child, suite, self.root, 2)
        err.seek(0)
        return passed, total, err.read()

    def test_matching_counts_pass(self) -> None:
        self.assertEqual(self.run_with("m1=2,m2=2")[:2], (True, 4))

    def test_a_module_that_is_never_started_fails_the_run(self) -> None:
        with mock.patch.object(parallel_tests, "ordered", lambda modules: modules[1:]):
            passed, total, said = self.run_with("m1=2,m2=2")
        self.assertEqual((passed, total), (False, 2))
        self.assertIn("2 tests ran, and discovery found 4", said)

    def test_a_short_module_fails_even_when_the_total_matches(self) -> None:
        passed, total, said = self.run_with("m1=1,m2=3")
        self.assertEqual((passed, total), (False, 4))
        self.assertIn("m1 ran 1 tests, and discovery found 2", said)

    def test_a_missing_count_fails_the_run(self) -> None:
        passed, _total, said = self.run_with("m1=none,m2=2")
        self.assertFalse(passed)
        self.assertIn("m1 left no test count", said)


if __name__ == "__main__":
    unittest.main()
