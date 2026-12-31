#!/usr/bin/env python3
"""`mise run local-check` runs the touched files' tests, or asks for the full
check when a changed module is imported by other code (harmonic-forge#2147)."""
from __future__ import annotations

import contextlib
import io
import os
import re
import subprocess
import sys
import tempfile
import tomllib
import unittest
from pathlib import Path
from unittest import mock

HERE = Path(__file__).resolve().parent
ROOT = HERE.parents[1]
sys.path.insert(0, str(HERE))
sys.path.insert(0, str(HERE.parent / "hooks"))
import check_receipt
import touched_tests as T

#: Stands in for tools/run_tests.py: the names the script replaces, and a main() that uses them.
RUNNER = '''
from pathlib import Path
import unittest
ROOT = Path(__file__).resolve().parent
TEST_DIRS = ["a", "b"]
def _test_files():
    return sorted(p for d in TEST_DIRS for p in (ROOT / d).glob("test_*.py"))
def build_suite():
    raise AssertionError("the full suite was built")
def main():
    result = unittest.TextTestRunner(verbosity=0).run(build_suite())
    print("RAN", *[p.stem for p in _test_files()], result.testsRun)
    return 0 if result.wasSuccessful() else 1
'''


def test_file(body: str = "", passes: bool = True) -> str:
    return (f"import unittest\n{body}\nclass C(unittest.TestCase):\n"
            f"    def test_it(self):\n        self.assertTrue({passes})\n")


class Repo(unittest.TestCase):
    """A scratch repo whose `origin/main` is its first commit."""

    count = 0

    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name).resolve()
        saved = list(sys.path)
        self.addCleanup(lambda: sys.path.__setitem__(slice(None), saved))
        # A test module is loaded by name, so each scratch repo uses its own names.
        Repo.count += 1
        self.n = f"zz{Repo.count}"
        env = mock.patch.dict(os.environ)
        env.start()
        self.addCleanup(env.stop)
        os.environ.pop("HF_CHECK_RECEIPT_SOURCE", None)
        self.git("init", "-q", "-b", "work")
        self.write("tools/run_tests.py", RUNNER)
        self.write(f"tools/a/lone{self.n}.py", "X = 1\n")
        self.write(f"tools/a/shared{self.n}.py", "X = 1\n")
        self.write(f"tools/b/user{self.n}.py", f"import shared{self.n}\n")
        self.write(f"tools/a/test_{self.n}_lone.py", test_file(f"import lone{self.n}"))
        self.write(f"tools/b/test_{self.n}_other.py", test_file())
        self.write("notes.txt", "one\n")

    def git(self, *args: str) -> str:
        return subprocess.run(["git", "-C", str(self.root), "-c", "user.email=t@t", "-c", "user.name=t", *args],
                              check=True, capture_output=True, text=True).stdout

    def write(self, path: str, text: str) -> None:
        (self.root / path).parent.mkdir(parents=True, exist_ok=True)
        (self.root / path).write_text(text)

    def commit(self) -> None:
        self.git("add", "-A")
        self.git("commit", "-q", "-m", "x")

    def base(self) -> None:
        self.commit()
        self.git("update-ref", "refs/remotes/origin/main", "HEAD")

    def run_it(self) -> tuple[int, str]:
        out = io.StringIO()
        with contextlib.redirect_stdout(out), contextlib.redirect_stderr(out):
            code = T.main(self.root)
        return code, out.getvalue()

    def refused(self, module: str, importer: str) -> None:
        code, out = self.run_it()
        self.assertEqual(code, 1, out)
        self.assertIn(f"{module} changed, and {importer} imports it", out)
        self.assertIn("run `mise run check`", out)
        self.assertNotIn("RAN", out)


class Runs(Repo):
    def test_only_the_tests_of_a_changed_module_run(self):
        self.base()
        self.write(f"tools/a/lone{self.n}.py", "X = 2\n")
        self.commit()
        code, out = self.run_it()
        self.assertEqual(code, 0, out)
        self.assertIn(f"RAN test_{self.n}_lone 1\n", out)

    def test_a_failing_touched_test_fails(self):
        self.write(f"tools/a/test_{self.n}_lone.py", test_file(f"import lone{self.n}", passes=False))
        self.base()
        self.write(f"tools/a/lone{self.n}.py", "X = 2\n")
        self.commit()
        self.assertEqual(self.run_it()[0], 1)

    def test_a_changed_test_runs(self):
        self.base()
        self.write(f"tools/b/test_{self.n}_other.py", test_file("Y = 1"))
        self.commit()
        self.assertIn(f"RAN test_{self.n}_other 1\n", self.run_it()[1])

    def test_a_test_that_names_a_changed_file_runs(self):
        self.write(f"tools/b/test_{self.n}_other.py", test_file("P = 'docs/notes.txt'"))
        self.base()
        self.write("notes.txt", "two\n")
        self.commit()
        self.assertIn(f"RAN test_{self.n}_other 1\n", self.run_it()[1])

    def test_a_test_that_names_a_changed_module_without_its_suffix_runs(self):
        self.write(f"tools/b/test_{self.n}_other.py", test_file(f"HOOKS = {{'lone{self.n}': 1}}"))
        self.write(f"tools/b/test_{self.n}_prose.py", test_file(f"P = 'see lone{self.n} for more'"))
        self.base()
        self.write(f"tools/a/lone{self.n}.py", "X = 2\n")
        self.commit()
        self.assertIn(f"RAN test_{self.n}_lone test_{self.n}_other 2\n", self.run_it()[1])

    def test_a_deleted_test_is_not_run(self):
        self.base()
        (self.root / f"tools/b/test_{self.n}_other.py").unlink()
        self.commit()
        code, out = self.run_it()
        self.assertEqual(code, 0, out)
        self.assertIn("no test that a check runs names these files", out)

    def test_no_test_names_the_change(self):
        self.base()
        self.write("notes.txt", "two\n")
        self.commit()
        code, out = self.run_it()
        self.assertEqual((code, "RAN" in out), (0, False), out)
        self.assertIn("no test that a check runs names these files", out)

    def test_a_changed_test_no_check_runs_is_named(self):
        self.base()
        self.write("tools/elsewhere/test_x.py", test_file())
        self.commit()
        code, out = self.run_it()
        self.assertEqual(code, 0, out)
        self.assertIn("tools/elsewhere/test_x.py is not run here", out)

    def test_an_unchanged_test_no_check_runs_is_named(self):
        self.write("tools/elsewhere/test_x.py", test_file(f"import lone{self.n}"))
        self.write("tools/elsewhere/test_y.py", test_file())
        self.base()
        self.write(f"tools/a/lone{self.n}.py", "X = 2\n")
        self.commit()
        code, out = self.run_it()
        self.assertEqual(code, 0, out)
        self.assertIn("tools/elsewhere/test_x.py is not run here", out)
        self.assertNotIn("test_y.py", out)

    def test_its_own_tests_always_run(self):
        self.write("tools/a/test_touched_tests.py", test_file())
        self.base()
        self.write("notes.txt", "two\n")
        self.commit()
        with mock.patch.dict(sys.modules):
            sys.modules.pop("test_touched_tests", None)
            self.assertIn("RAN test_touched_tests 1\n", self.run_it()[1])

    def test_a_test_that_does_not_parse_is_run_and_fails(self):
        self.write(f"tools/b/test_{self.n}_other.py", "def (\n")
        self.base()
        self.write("notes.txt", "two\n")
        self.commit()
        with self.assertRaises(SyntaxError):  # a traceback and exit 1 from the command line
            self.run_it()

    def test_the_shared_runner_module_is_left_alone(self):
        self.base()
        self.write(f"tools/a/lone{self.n}.py", "X = 2\n")
        self.commit()
        with mock.patch.dict(sys.modules):
            sentinel = type(sys)("run_tests")
            sys.modules["run_tests"] = sentinel
            before = dict(vars(sentinel))
            self.assertEqual(self.run_it()[0], 0)
            self.assertIs(sys.modules["run_tests"], sentinel)
            self.assertEqual(vars(sentinel), before)
        self.assertNotEqual(T.private_runner(self.root).__name__, "run_tests")

    def test_l1_posts_scratch_check_runs_nothing(self):
        self.base()
        self.write(f"tools/a/shared{self.n}.py", "X = 2\n")
        self.commit()
        os.environ[check_receipt.SOURCE_ENV] = check_receipt.L1_POST_SOURCE
        code, out = self.run_it()
        self.assertEqual((code, "RAN" in out), (0, False), out)
        self.assertIn("skipped in l1-post's scratch check", out)


class Refuses(Repo):
    def test_a_changed_shared_module(self):
        self.base()
        self.write(f"tools/a/shared{self.n}.py", "X = 2\n")
        self.commit()
        self.refused(f"tools/a/shared{self.n}.py", f"tools/b/user{self.n}.py")

    def test_a_shared_module_deleted_with_its_importer(self):
        self.base()
        (self.root / f"tools/a/shared{self.n}.py").unlink()
        (self.root / f"tools/b/user{self.n}.py").unlink()
        self.commit()
        self.refused(f"tools/a/shared{self.n}.py", f"tools/b/user{self.n}.py")

    def test_a_renamed_shared_module(self):
        self.base()
        self.git("mv", f"tools/a/shared{self.n}.py", f"tools/a/moved{self.n}.py")
        self.commit()
        self.refused(f"tools/a/shared{self.n}.py", f"tools/b/user{self.n}.py")

    def test_an_importer_added_by_the_branch(self):
        self.base()
        self.write(f"tools/a/lone{self.n}.py", "X = 2\n")
        self.write("tools/b/newuser.py", f"from pkg import lone{self.n}\n")
        self.commit()
        self.refused(f"tools/a/lone{self.n}.py", "tools/b/newuser.py")

    def test_an_importer_with_a_python_first_line_and_no_suffix(self):
        self.write("tools/b/runner", f"#!/usr/bin/env python3\nimport lone{self.n}\n")
        self.base()
        self.write(f"tools/a/lone{self.n}.py", "X = 2\n")
        self.commit()
        self.refused(f"tools/a/lone{self.n}.py", "tools/b/runner")

    def test_an_importer_that_loads_it_by_name_or_path(self):
        for text in (f"import importlib\nimportlib.import_module('lone{self.n}')\n",
                     f"import importlib.util\nP = 'tools/a/lone{self.n}.py'\n",
                     f"from importlib import util\nP = 'tools/a/lone{self.n}.py'\n",
                     f"__import__('lone{self.n}')\n"):
            with self.subTest(text=text):
                self.assertTrue(T.imports(text.encode(), f"tools/a/lone{self.n}.py"))
        self.assertFalse(T.imports(f"P = 'lone{self.n}'\n".encode(), f"tools/a/lone{self.n}.py"))

    def test_a_module_a_shell_script_imports(self):
        self.write("tools/a/emit.py", "X = 1\n")
        self.base()
        self.write("tools/a/emit.py", "X = 2\n")
        self.commit()
        self.refused("tools/a/emit.py", "tools/telemetry/transcript_backup.sh")

    def test_a_file_that_does_not_parse_counts_as_an_importer(self):
        self.write("tools/b/broken.py", "def (\n")
        self.base()
        self.write(f"tools/a/lone{self.n}.py", "X = 2\n")
        self.commit()
        self.refused(f"tools/a/lone{self.n}.py", "tools/b/broken.py")

    def test_a_changed_file_that_does_not_parse(self):
        self.write("tools/a/script", "#!/usr/bin/env python3\n")
        self.base()
        for path, text in ((f"tools/a/lone{self.n}.py", "def (\n"),
                           (f"tools/b/test_{self.n}_other.py", "def (\n"),
                           ("tools/elsewhere/test_x.py", "def (\n"),
                           ("tools/a/script", "#!/usr/bin/env python3\ndef (\n")):
            with self.subTest(path=path):
                self.git("checkout", "-q", "--detach", "origin/main")
                self.write(path, text)
                self.commit()
                code, out = self.run_it()
                self.assertEqual((code, "RAN" in out), (1, False), out)
                self.assertIn(f"{path} does not parse; run `mise run check`", out)

    def test_the_command_exits_with_the_refusal(self):
        script = self.root / "tools" / "gate" / "touched_tests.py"
        script.parent.mkdir()
        script.write_bytes(Path(T.__file__).read_bytes())
        self.base()
        self.write(f"tools/a/shared{self.n}.py", "X = 2\n")
        self.commit()
        done = subprocess.run([sys.executable, str(script)], cwd=self.root, capture_output=True, text=True)
        self.assertEqual(done.returncode, 1, done.stdout)
        self.assertIn(f"tools/a/shared{self.n}.py changed", done.stderr)

    def test_a_test_file_that_other_code_imports(self):
        self.write("tools/b/table.py", f"import test_{self.n}_other\n")
        self.base()
        self.git("mv", f"tools/b/test_{self.n}_other.py", f"tools/b/test_{self.n}_moved.py")
        self.commit()
        self.refused(f"tools/b/test_{self.n}_other.py", "tools/b/table.py")

    def test_no_merge_base(self):
        self.commit()
        code, out = self.run_it()
        self.assertEqual(code, 1, out)
        self.assertIn("git merge-base failed", out)
        self.assertIn("run `mise run check`", out)


class LiveTree(unittest.TestCase):
    def tracked(self) -> list[str]:
        out = subprocess.run(["git", "-C", str(ROOT), "ls-files", "-z"], check=True, capture_output=True, text=True)
        return [path for path in out.stdout.split("\0")
                if path and (ROOT / path).is_file() and not (ROOT / path).is_symlink()]

    def test_worktree_tests_are_discovered(self):
        files = set(T.private_runner(ROOT)._test_files())
        for name in ("test_busy_lock.py", "test_busy_stamp.py", "test_worktree_gc.py", "test_busy_run.py"):
            self.assertIn(ROOT / "tools" / "worktree" / name, files)

    def test_no_two_test_files_share_a_module_name(self):
        names = [path.stem for path in T.private_runner(ROOT)._test_files()]
        self.assertEqual(sorted(names), sorted(set(names)))

    def test_the_shell_list_is_what_shell_scripts_and_mise_tasks_import(self):
        tracked = self.tracked()
        modules = {Path(path).stem for path in tracked if path.endswith(".py") and not T.is_test(path)}
        statement = re.compile(r"""(?:^|[\s;'"])(?:import\s+(\w+(?:\s*,\s*\w+)*)|from\s+(\w+)\s+import\b)"""
                               r"""|__import__\(["'](\w+)""")
        found: dict[str, set[str]] = {}
        for path in tracked:
            text = (ROOT / path).read_bytes().decode(errors="replace")
            shell = path.endswith(".sh") or re.match(r"#!.*\b(ba|da|z)?sh\b", text)
            if path != "mise.toml" and not shell:
                continue
            for line in text.splitlines():
                if line.lstrip().startswith("#"):
                    continue
                for match in statement.finditer(line):
                    for name in re.split(r"\s*,\s*", match[1] or match[2] or match[3]):
                        if name in modules:
                            found.setdefault(name, set()).add(path)
        self.assertEqual(set(found), set(T.SHELL_IMPORTS),
                         "update SHELL_IMPORTS in tools/gate/touched_tests.py, then run `mise run check`: "
                         f"shell code imports {found}")
        for name, path in T.SHELL_IMPORTS.items():
            self.assertIn(path, found[name], name)

    def test_the_step_does_not_import_its_own_test(self):
        self.assertFalse(T.imports(Path(T.__file__).read_bytes(), "tools/gate/test_touched_tests.py"))

    def test_lane_queue_run_is_read_as_python(self):
        self.assertIn("tools/lane/lane-queue-run", T.python_sources(ROOT, "HEAD"))

    def test_local_check_runs_this_first(self):
        tasks = tomllib.loads((ROOT / "mise.toml").read_text(encoding="utf-8"))["tasks"]
        steps = re.findall(r"^(?:! .*\|\| )?(?:python3 (tools/[\w/.-]+\.py)|claude plugin test)",
                           tasks["local-check"]["run"], re.M)
        self.assertEqual(steps[0], "tools/gate/touched_tests.py")
        lines = tasks["local-check"]["run"].splitlines()
        self.assertEqual(lines[0], "set -e")
        self.assertEqual(sum(bool(re.fullmatch(r"python3 tools/gate/touched_tests\.py(\s+#.*)?", line))
                             for line in lines), 1, "a failure of this step must stop the task")
        self.assertNotIn("touched_tests", tasks["check"]["run"] + str(tasks["ci-check"]["run"]))


    def test_l1_post_marks_its_scratch_check(self):
        source = (ROOT / "tools" / "gh" / "l1_post.py").read_text(encoding="utf-8")
        self.assertIn("check_env[check_receipt.SOURCE_ENV] = check_receipt.L1_POST_SOURCE\n", source)


if __name__ == "__main__":
    unittest.main()
