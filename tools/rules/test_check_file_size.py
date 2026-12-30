"""Tests for check_file_size.py (harmonic-forge#2251), over scratch git repositories."""
from __future__ import annotations

import os
import re
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
import check_file_size as size  # noqa: E402

SCRIPT = Path(__file__).resolve().parent / "check_file_size.py"
REPO = Path(__file__).resolve().parents[2]
ENV = {**{k: v for k, v in os.environ.items() if not k.startswith("GIT_")},
       "GIT_CONFIG_GLOBAL": os.devnull, "GIT_CONFIG_SYSTEM": os.devnull,
       "GIT_AUTHOR_NAME": "t", "GIT_AUTHOR_EMAIL": "t@localhost",
       "GIT_COMMITTER_NAME": "t", "GIT_COMMITTER_EMAIL": "t@localhost"}
HEADER = "# Size analysis: it belongs together because every line reads one file format.\n"


def lines(count: int, tag: str = "x") -> str:
    return "".join(f"{tag}{n} = {n}\n" for n in range(count))


class Scratch(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name) / "repo"
        self.root.mkdir()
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

    def run_check(self, *args: str, cwd: Path | None = None) -> tuple[int, str]:
        done = subprocess.run([sys.executable, str(SCRIPT), *args], cwd=cwd or self.root, env=ENV,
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
