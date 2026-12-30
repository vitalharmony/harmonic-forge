"""Tests for check_file_size.py (harmonic-forge#2251, #2283), over scratch git repositories."""
from __future__ import annotations

import json
import os
import re
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
import check_file_size as size

SCRIPT = Path(__file__).resolve().parent / "check_file_size.py"
REPO = Path(__file__).resolve().parents[2]
ENV = {**{k: v for k, v in os.environ.items() if not k.startswith(("GIT_", "GITHUB_")) and k != "CODE_CHECK_LOG"},
       "GIT_CONFIG_GLOBAL": os.devnull, "GIT_CONFIG_SYSTEM": os.devnull,
       "GIT_AUTHOR_NAME": "t", "GIT_AUTHOR_EMAIL": "t@localhost",
       "GIT_COMMITTER_NAME": "t", "GIT_COMMITTER_EMAIL": "t@localhost"}
HEADER = "# Size analysis: it belongs together because every line reads one file format.\n"


def lines(count: int, tag: str = "x") -> str:
    return "".join(f"{tag}{n} = {n}\n" for n in range(count))


def function(count: int, name: str = "work", doc: str = "", tag: str = "x", indent: str = "") -> str:
    """A function whose body, without its docstring, is `count` lines."""
    body = [f'    """{doc}"""'] if doc else []
    body += [f"    {tag}{n} = {n}" for n in range(count)]
    return "".join(f"{indent}{line}\n" for line in [f"def {name}():", *body])


class Scratch(unittest.TestCase):
    """A scratch repository, and a scratch telemetry store for what the check logs."""
    script = SCRIPT

    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name) / "repo"
        self.root.mkdir()
        self.env = {**ENV, "HARMONIC_FORGE_TELEMETRY_STORE": str(Path(tmp.name) / "store")}
        self.git("init", "-q", "-b", "main")

    def git(self, *args: str, cwd: Path | None = None) -> str:
        return subprocess.run(["git", *args], cwd=cwd or self.root, env=ENV, check=True,
                              capture_output=True, text=True).stdout.strip()

    def write(self, path: str, text: str) -> None:
        at = self.root / path
        at.parent.mkdir(parents=True, exist_ok=True)
        at.write_text(text, encoding="utf-8")
        self.git("add", path)

    def commit(self, message: str = "c") -> str:
        self.git("commit", "-q", "--allow-empty", "-m", message)
        return self.git("rev-parse", "HEAD")

    def settle(self) -> None:
        """Make what is written so far the base: `HEAD` is an empty commit on top of it."""
        self.commit()
        self.commit()

    def run_check(self, *args: str, cwd: Path | None = None) -> tuple[int, str]:
        done = subprocess.run([sys.executable, str(self.script), *args], cwd=cwd or self.root, env=self.env,
                              capture_output=True, text=True, check=False)
        return done.returncode, done.stdout + done.stderr


class AsksForAnalysis(Scratch):
    def setUp(self):
        super().setUp()
        self.write("tools/a.py", lines(290))
        self.write("tools/big.py", lines(400))
        self.commit()
        self.commit("the branch point's child, so HEAD has a parent")

    def assert_asks(self, path: str) -> None:
        code, out = self.run_check()
        self.assertEqual(code, 1, out)
        self.assertIn(path, out)
        self.assertIn("What one responsibility does this file have?", out)
        self.assertIn("Why is it better kept together than split?", out)

    def assert_grew(self, message: str) -> None:
        code, out = self.run_check()
        self.assertEqual(code, 0, out)
        self.assertIn(message, out)

    def assert_silent(self) -> None:
        self.assertEqual(self.run_check(), (0, ""))

    def test_a_new_file_past_the_threshold_with_no_analysis_fails(self):
        self.write("tools/new.py", lines(301))
        self.assert_asks("tools/new.py is 301 lines")

    def test_the_message_names_the_code_standard(self):
        self.write("tools/new.py", lines(301))
        self.assertIn("The standard: rules/code-standard.md in the forge checkout.", self.run_check()[1])

    def test_a_new_file_at_the_threshold_passes(self):
        self.write("tools/new.py", lines(300))
        self.assert_silent()

    def test_the_header_line_is_the_answer(self):
        self.write("tools/new.py", HEADER + lines(300))
        self.assert_silent()

    def test_an_answer_may_open_with_a_quote_or_other_mark(self):
        for answer in ('"It belongs together because x"', "`run` is one parser", "** one parser", "- one parser"):
            with self.subTest(answer=answer):
                self.write("tools/new.py", f"# Size analysis: {answer}\n" + lines(300))
                self.assert_silent()

    def test_the_header_ends_at_its_fortieth_line(self):
        self.write("tools/new.py", lines(39) + HEADER + lines(300, "y"))
        self.assert_silent()
        self.write("tools/new.py", lines(40) + HEADER + lines(300, "y"))
        self.assert_asks("tools/new.py")

    def test_an_empty_answer_is_none(self):
        for text in ("# Size analysis:\n" + lines(300), "/* Size analysis: */\n" + lines(300)):
            with self.subTest(text=text[:20]):
                self.write("tools/new.py", text)
                self.assert_asks("tools/new.py")

    def test_a_file_that_crosses_the_threshold_fails(self):
        self.write("tools/a.py", lines(310))
        self.assert_asks("tools/a.py is 310 lines")

    def test_a_file_at_the_threshold_that_grows_by_one_line_fails(self):
        self.write("tools/edge.py", lines(300))
        self.commit()
        self.commit()
        self.write("tools/edge.py", lines(301))
        self.assert_asks("tools/edge.py is 301 lines")

    def test_every_source_type_is_counted(self):
        for suffix in ("py", "ts", "tsx", "js", "mjs", "sh"):
            with self.subTest(suffix=suffix):
                self.write(f"tools/new.{suffix}", lines(301))
                self.assert_asks(f"tools/new.{suffix} is 301 lines")

    def test_an_edit_that_is_not_staged_is_seen(self):
        (self.root / "tools/a.py").write_text(lines(310), encoding="utf-8")
        self.assert_asks("tools/a.py is 310 lines")

    def test_an_executable_script_is_counted(self):
        self.write("tools/x.sh", lines(500))
        (self.root / "tools/x.sh").chmod(0o755)
        self.git("add", "tools/x.sh")
        self.assertTrue(self.git("ls-files", "-s", "tools/x.sh").startswith("100755"))
        self.assert_asks("tools/x.sh is 500 lines")

    def test_growth_past_the_threshold_is_reported_and_passes(self):
        self.write("tools/big.py", lines(420))
        self.assert_grew("tools/big.py grew by 20 lines to 420")

    def test_a_split_passes_with_no_message(self):
        self.write("tools/whole.py", lines(900))
        self.commit()
        self.commit()
        self.write("tools/whole.py", lines(280))
        for part, tag in (("one", "p"), ("two", "q"), ("three", "r")):
            self.write(f"tools/{part}.py", lines(210, tag))
        self.assert_silent()

    def test_a_renamed_file_is_compared_with_its_old_path(self):
        self.git("mv", "tools/big.py", "tools/moved.py")
        self.assert_silent()

    def test_a_file_moved_in_from_where_the_threshold_does_not_apply_is_new(self):
        for old in ("scripts/1-fix.py", "tests/helper.py", "tools/runner"):
            with self.subTest(old=old):
                self.write(old, lines(500, "z"))
                self.commit()
                self.commit()
                self.git("mv", old, "tools/live.py")
                self.assert_asks("tools/live.py is 500 lines")
                self.git("reset", "-q", "--hard")

    def test_a_file_that_replaces_a_link_is_new(self):
        (self.root / "tools/link.py").symlink_to("big.py")
        self.git("add", "tools/link.py")
        self.commit()
        self.commit()
        (self.root / "tools/link.py").unlink()
        self.write("tools/link.py", lines(500))
        self.assert_asks("tools/link.py is 500 lines")

    def test_a_deleted_file_is_no_change_to_size(self):
        self.git("rm", "-q", "tools/big.py")
        self.assert_silent()

    def test_what_is_left_out(self):
        for path in ("tools/test_x.py", "tools/x_test.py", "ui/x.test.ts", "tests/x.py", "a/testdata/x.py",
                     "a/fixtures/x.sh", "scripts/1-fix.py", "docs/x.md"):
            self.write(path, lines(500))
        self.assert_silent()

    def test_only_the_scripts_directory_at_the_root_is_left_out(self):
        self.write("skills/x/scripts/live.py", lines(500))
        self.assert_asks("skills/x/scripts/live.py")


class LongFunctions(Scratch):
    def setUp(self):
        super().setUp()
        self.write("tools/a.py", function(100) + function(150, "long", tag="y"))
        self.settle()

    def assert_asks(self, *names: str) -> None:
        code, out = self.run_check()
        self.assertEqual(code, 1, out)
        for name in names:
            self.assertIn(name, out)
        self.assertEqual(out.count("past the threshold of 100"), len(names), out)
        self.assertIn("rules/code-standard.md", out)

    def assert_silent(self) -> None:
        self.assertEqual(self.run_check(), (0, ""))

    def test_a_function_at_the_threshold_passes_and_one_line_more_asks(self):
        self.write("tools/new.py", function(100))
        self.assert_silent()
        self.write("tools/new.py", function(101))
        self.assert_asks("tools/new.py:1 function work is 101 lines")

    def test_the_docstring_and_the_signature_are_not_counted(self):
        self.write("tools/new.py", function(100, doc="One.\n\n    Two.\n    ").replace("work()", "work(\n    a,\n    b,\n)"))
        self.assert_silent()

    def test_the_answer_is_in_the_functions_own_docstring(self):
        self.write("tools/new.py", function(101, doc="Size analysis: it is one parser."))
        self.assert_silent()
        self.write("tools/new.py", function(101, doc="Size analysis:"))
        self.assert_asks("function work")
        self.write("tools/new.py", "# Size analysis: the file's own answer is not the function's.\n" + function(101))
        self.assert_asks("function work")

    def test_a_function_that_crosses_the_threshold_asks(self):
        self.write("tools/a.py", function(101) + function(150, "long", tag="y"))
        self.assert_asks("function work is 101 lines")

    def test_methods_and_nested_functions_count_on_their_own(self):
        self.write("tools/new.py", "class C:\n" + function(101, "m", indent="    ")
                   + "def outer():\n" + function(101, "inner", tag="z", indent="    "))
        self.assert_asks("function C.m is 101", "function outer is 102", "function outer.inner is 101")

    def test_growth_of_a_long_function_is_reported_and_passes(self):
        self.write("tools/a.py", function(100) + function(160, "long", tag="y"))
        code, out = self.run_check()
        self.assertEqual(code, 0, out)
        self.assertIn("function long grew by 10 lines to 160", out)

    def test_a_long_function_that_moves_or_is_renamed_is_not_asked(self):
        long = function(150, "long", tag="y")
        for name, there in (("moved", long), ("renamed", function(150, "other", tag="y")),
                            ("moved into a class", "class C:\n" + function(150, "long", tag="y", indent="    "))):
            with self.subTest(name):
                self.write("tools/a.py", function(100))
                self.write("tools/b.py", there)
                self.assert_silent()
        self.git("rm", "-q", "-f", "tools/a.py")
        self.assert_silent()

    def test_a_long_function_that_moves_and_grows_is_reported_and_not_asked(self):
        self.write("tools/a.py", function(100))
        self.write("tools/b.py", function(152, "long", tag="y"))
        code, out = self.run_check()
        self.assertEqual(code, 0, out)
        self.assertIn("tools/b.py:1 function long grew by 2 lines to 152", out)

    def test_a_long_function_in_a_renamed_file_is_not_asked(self):
        self.git("mv", "tools/a.py", "tools/b.py")
        self.assert_silent()

    def test_a_second_long_function_of_the_same_name_asks(self):
        self.write("tools/b.py", function(150, "long", tag="new"))
        self.assert_asks("tools/b.py:1 function long")

    def test_tests_and_other_languages_are_left_out(self):
        self.write("tools/test_x.py", function(150, tag="z"))
        self.write("tools/x.sh", "work() {\n" + "x=1\n" * 150 + "}\n")
        self.assert_silent()

    def test_a_file_that_does_not_parse_is_named_and_skipped(self):
        self.write("tools/bad.py", "def broken(:\n" + lines(150))
        code, out = self.run_check()
        self.assertEqual((code, out.count("tools/bad.py does not parse")), (0, 1), out)


class CutComments(Scratch):
    def note(self, before: int, after: int, code_lines: int) -> str:
        self.write("tools/c.py", "# why\n" * before + lines(code_lines))
        self.settle()
        self.write("tools/c.py", "# why\n" * after + lines(code_lines))
        code, out = self.run_check()
        self.assertEqual(code, 0, out)
        return out

    def test_five_comments_cut_to_end_just_under_the_threshold_is_reported(self):
        self.assertIn("tools/c.py lost 5 comment lines and ends at 295 lines", self.note(10, 5, 290))

    def test_four_comments_or_a_file_that_ends_elsewhere_is_not(self):
        for before, after, code_lines in ((9, 5, 290), (10, 5, 244)):
            with self.subTest(before=before, code_lines=code_lines):
                self.assertEqual(self.note(before, after, code_lines), "")


class TheLog(Scratch):
    """harmonic-forge#2283: one event when the check asks, none otherwise."""

    def events(self) -> list[dict]:
        store = Path(self.env["HARMONIC_FORGE_TELEMETRY_STORE"])
        return [json.loads(row) for path in sorted(store.rglob("*.jsonl")) for row in path.read_text().splitlines()]

    def setUp(self):
        super().setUp()
        self.write("tools/big.py", lines(400))
        self.settle()
        self.git("remote", "add", "origin", "git@github.com:Some-Org/Some-Repo.git")

    def test_an_ask_leaves_one_event_that_names_the_repo_from_its_remote(self):
        self.write("tools/new.py", lines(500) + function(101))
        self.assertEqual(self.run_check()[0], 1)
        event, = self.events()
        self.assertEqual((event["source"], event["event_type"], event["subject_id"], event["repo"], event["attrs"]),
                         ("code-check", "check.asked", "file-size", "some-org/some-repo",
                          {"check": "file-size", "outcome": "asked"}))
        self.assertRegex(event["ts"], r"^\d{4}-\d\d-\d\dT\d\d:\d\d:\d\dZ$")

    def test_a_pass_a_report_and_no_base_leave_none(self):
        self.assertEqual(self.run_check()[0], 0)
        self.write("tools/big.py", lines(420))
        self.assertIn("grew by", self.run_check()[1])
        self.git("checkout", "-q", "--orphan", "alone")
        self.commit()
        self.assertEqual(self.run_check()[0], 2)
        self.assertEqual(self.events(), [])

    def test_in_ci_the_line_goes_to_the_file_and_not_to_the_store(self):
        self.write("tools/new.py", lines(500))
        log = self.root.parent / "log.jsonl"
        self.env |= {"GITHUB_ACTIONS": "true", "GITHUB_REPOSITORY": "o/r", "CODE_CHECK_LOG": str(log)}
        self.assertEqual(self.run_check()[0], 1)
        line = json.loads(log.read_text())
        self.assertEqual((set(line), line["check"], line["repo"], line["outcome"]),
                         ({"check", "repo", "date", "outcome"}, "file-size", "o/r", "asked"))
        self.assertEqual(self.events(), [])

    def test_in_ci_without_the_file_it_says_so_and_stores_nothing(self):
        self.write("tools/new.py", lines(500))
        self.env["GITHUB_ACTIONS"] = "true"
        code, out = self.run_check()
        self.assertEqual((code, out.count("not logged")), (1, 1), out)
        self.assertEqual(self.events(), [])

    def test_a_log_that_cannot_be_written_does_not_change_the_answer(self):
        self.env["CODE_CHECK_LOG"] = str(self.root)
        self.assertEqual(self.run_check(), (0, ""))
        self.write("tools/new.py", lines(500))
        code, out = self.run_check()
        self.assertEqual((code, out.count("not logged")), (1, 1), out)


class TheBase(Scratch):
    def test_no_parent_and_no_origin_main_refuses(self):
        self.write("tools/new.py", lines(500))
        self.commit()
        code, out = self.run_check()
        self.assertEqual(code, 2, out)
        self.assertIn("Fetch more history", out)

    def test_no_shared_history_refuses(self):
        self.commit("theirs")
        self.git("update-ref", "refs/remotes/origin/main", "HEAD")
        self.git("checkout", "-q", "--orphan", "other")
        self.commit("ours")
        self.commit("ours again, so HEAD has a parent")
        code, out = self.run_check()
        self.assertEqual(code, 2, out)
        self.assertIn("share no history", out)

    def test_a_branch_is_compared_with_where_it_left_main(self):
        fork = self.commit()
        self.git("checkout", "-q", "-b", "feat")
        self.write("tools/new.py", lines(500))
        self.commit()
        self.commit("later work does not hide it")
        self.git("checkout", "-q", "main")
        self.commit("main moved")
        self.git("update-ref", "refs/remotes/origin/main", "main")
        self.git("checkout", "-q", "feat")
        self.assertEqual(size.base_commit(self.root), fork)
        self.assertIn("tools/new.py is 500 lines", self.run_check()[1])

    def test_on_main_it_is_the_first_parent(self):
        parent = self.commit()
        self.commit()
        self.git("update-ref", "refs/remotes/origin/main", "HEAD")
        self.assertEqual(size.base_commit(self.root), parent)

    def test_in_a_clone_two_commits_deep_it_is_the_first_parent(self):
        self.commit()
        parent = self.commit()
        self.write("tools/new.py", lines(500))
        self.commit()
        clone = self.root.parent / "clone"
        self.git("clone", "-q", "--depth", "2", f"file://{self.root}", str(clone), cwd=self.root.parent)
        self.git("update-ref", "-d", "refs/remotes/origin/main", cwd=clone)
        self.assertEqual(size.base_commit(clone), parent)
        self.assertIn("tools/new.py is 500 lines", self.run_check(cwd=clone)[1])

    def test_two_named_commits_are_compared_without_the_working_tree(self):
        base = self.commit()
        self.write("tools/new.py", lines(500))
        head = self.commit()
        self.git("rm", "-q", "tools/new.py")
        code, out = self.run_check("--base", base, "--head", head)
        self.assertEqual(code, 1, out)
        self.assertIn("tools/new.py is 500 lines", out)


class OnePlace(unittest.TestCase):
    def test_no_rule_states_the_number(self):
        texts = [REPO / "3-lane-protocol.md", REPO / "tools/rules/registry.toml", *sorted((REPO / "rules").glob("*.md"))]
        self.assertGreater(len(texts), 5)
        for path in texts:
            found = re.findall(r"300[- ]lines?|line[ \n]+cap", path.read_text(encoding="utf-8"), re.IGNORECASE)
            self.assertEqual(found, [], path.name)


if __name__ == "__main__":
    unittest.main()
