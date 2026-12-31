"""The release review's seven code numbers (harmonic-forge#2285)."""
from __future__ import annotations

import contextlib
import io
import os
import sys
import unittest
from pathlib import Path
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parent))
from review_fixtures import FORGE, HRSE, Fixture, git
import code_numbers

BLOCK = "".join(f"    total = total + step_{number}(value)\n" for number in range(8))


def function(name: str, lines: int) -> str:
    return f"def {name}():\n" + "".join(f"    x_{number} = 1\n" for number in range(lines))


class Case(Fixture):
    def setUp(self) -> None:
        super().setUp()
        patch = mock.patch.dict(os.environ)
        patch.start()
        self.addCleanup(patch.stop)
        os.environ.pop("GITHUB_REPOSITORY", None)  # CI names its own repo there
        self.write(self.forge, "tools/a.py", "import b  # noqa: F401\n# Import cycle: they share one table\n"
                   + function("long_one", 101))
        self.write(self.forge, "tools/b.py", "import a\n")
        self.write(self.forge, "tools/one.py", f"def one(value, total):\n{BLOCK}")
        self.write(self.forge, "tools/two.py", f"def two(value, total):\n{BLOCK}")
        self.write(self.forge, "tools/big.sh", "# Size analysis: one job\n" + "true\n" * 300)
        self.write(self.forge, "tools/test_big.py", "import a  # noqa\n" * 500)  # a test counts nowhere
        self.base = self.commit(self.forge)

    def run_command(self, *args: str, root: Path | None = None) -> tuple[int, dict[str, str]]:
        shown = io.StringIO()
        with contextlib.redirect_stdout(shown), contextlib.redirect_stderr(io.StringIO()):
            code = code_numbers.main(["--root", str(root or self.forge), *args])
        return code, dict(line.split(": ", 1) for line in shown.getvalue().splitlines())

    def rows(self, commit: str, earlier_sha: str | None = None, earlier: list[dict] | None = None) -> list[dict]:
        return code_numbers.rows(FORGE, self.forge, commit, earlier_sha, {row["id"]: row for row in earlier or []})

    def grow(self, name: str = "tools/big.sh", lines: int = 10) -> str:
        path = self.forge / name
        self.write(self.forge, name, path.read_text(encoding="utf-8") + "true\n" * lines)
        return self.commit(self.forge)


class CommandTests(Case):
    def test_it_prints_every_number_and_reads_no_uncommitted_edit(self):
        self.write(self.forge, "tools/b.py", "x = 1\n" * 900)
        self.write(self.forge, "tools/new.py", "x = 1\n" * 900)
        self.assertEqual(self.run_command("--at", self.base), (0, {
            "biggest_file": "301 tools/big.sh", "files_over": "1", "functions_over": "1", "copied_blocks": "1",
            "imports_on_a_cycle": "2", "reasons": "2", "bypasses": "1"}))

    def test_with_an_earlier_commit_it_prints_every_change_and_the_files_behind_a_rise(self):
        for name, count in (("c", 1), ("d", 3), ("e", 2), ("f", 2)):
            self.write(self.forge, f"tools/{name}.py", "x = 1  # noqa\n" * count)
        self.write(self.forge, "tools/two.py", "x = 1\n")
        self.grow()
        self.assertEqual(self.run_command("--since", self.base), (0, {
            "biggest_file": "311 (+10) tools/big.sh", "files_over": "1 (+0)", "functions_over": "1 (+0)",
            "copied_blocks": "0 (-1)", "imports_on_a_cycle": "2 (+0)", "reasons": "2 (+0)",
            "bypasses": "9 (+8) tools/d.py tools/e.py tools/f.py"}))

    def test_a_folder_inside_the_checkout_gives_the_same_numbers(self):
        self.assertEqual(self.run_command(root=self.forge / "tools"), self.run_command())

    def test_a_changed_threshold_is_no_rise_and_no_fall(self):
        later = self.commit(self.forge)
        with mock.patch.object(code_numbers.size, "SIZE_THRESHOLD", 1), \
                mock.patch.object(code_numbers.size, "FUNCTION_THRESHOLD", 1):
            _, shown = self.run_command("--at", later, "--since", self.base)
        self.assertEqual((shown["files_over"], shown["functions_over"]), ("5 (+0)", "3 (+0)"))

    def test_a_root_or_a_commit_that_cannot_be_read_exits_2(self):
        for args in (("--at", "nope"), ("--root", str(self.top))):
            with self.subTest(args):
                self.assertEqual(self.run_command(*args), (2, {}))


class UnavailableTests(Case):
    def assert_unavailable(self, shown: dict[str, str], reason: str, *names: str) -> None:
        self.assertEqual({name for name, text in shown.items() if text.startswith("unavailable: ")}, set(names))
        for name in names:
            self.assertIn(reason, shown[name])

    def test_a_file_that_does_not_parse_is_named_by_the_numbers_that_need_it(self):
        self.write(self.forge, "tools/bad.py", "def (:\n")
        bad = self.commit(self.forge)
        self.assert_unavailable(self.run_command()[1], "tools/bad.py does not parse", *code_numbers.NEED_PYTHON)
        (self.forge / "tools/bad.py").unlink()
        self.commit(self.forge)
        shown = self.run_command("--since", bad)[1]
        for name in code_numbers.NUMBERS:
            self.assertEqual("(change unavailable: tools/bad.py" in shown[name], name in code_numbers.NEED_PYTHON)

    def test_an_earlier_commit_that_is_not_there_makes_every_change_unavailable(self):
        code, shown = self.run_command("--since", "f" * 40)
        self.assertEqual((code, len(shown)), (0, 7))
        for text in shown.values():
            self.assertRegex(text, r"^\d+ \(change unavailable: f{40} is not a commit here\)")

    def test_a_folder_with_no_counted_file_is_never_zero(self):
        pair = ("copied_blocks", "imports_on_a_cycle")
        self.assert_unavailable(self.run_command("--scope", "tools", "--scope", "gone")[1], "in gone", *pair)
        self.assert_unavailable(self.run_command("--scope", "tool")[1], "in tool", *pair)
        self.write(self.forge, "web/a.ts", "const a = 1\n")
        self.commit(self.forge)
        self.assert_unavailable(self.run_command("--scope", "web/")[1], "no Python file in web", pair[1])
        shown = self.run_command("--scope", "web", "--since", self.base)[1]
        self.assertEqual(shown["copied_blocks"], "0 (change unavailable: no counted source file in web)")

    def test_a_folder_with_only_shell_has_neither_copies_nor_imports(self):
        self.write(self.forge, "bin/run.sh", "true\n")
        self.commit(self.forge)
        shown = self.run_command("--scope", "bin")[1]
        self.assert_unavailable(shown, "in bin", "copied_blocks", "imports_on_a_cycle")

    def test_a_repo_with_no_known_folders_needs_a_scope(self):
        git(self.forge, "remote", "set-url", "origin", "https://github.com/acme/other.git")
        self.assert_unavailable(self.run_command()[1], "--scope", "copied_blocks", "imports_on_a_cycle")
        self.assertEqual(self.run_command("--scope", "tools")[1]["imports_on_a_cycle"], "2")

    def test_a_repo_with_no_source_file_has_no_numbers(self):
        other = self.checkout("hrse", HRSE)
        self.commit(other)
        self.assert_unavailable(self.run_command(root=other)[1], "holds no counted source file", *code_numbers.NUMBERS)

    def test_hrse_is_read_in_its_two_code_folders_from_its_package_root(self):
        other = self.checkout("hrse", HRSE)
        self.write(other, "backend/app/x.py", "from app.y import f\n")
        self.write(other, "backend/app/y.py", "from app.x import g\n")
        self.write(other, "frontend/src/one.ts", BLOCK)
        self.write(other, "frontend/src/two.ts", BLOCK)
        self.write(other, "elsewhere/three.py", BLOCK.replace("    ", ""))
        self.commit(other)
        shown = self.run_command(root=other)[1]
        self.assertEqual((shown["copied_blocks"], shown["imports_on_a_cycle"]), ("1", "2"))


class RowTests(Case):
    def number(self, rows: list[dict], name: str = "biggest_file") -> dict:
        return next(row["measurements"] for row in rows if row["id"] == f"code:{FORGE}:{name}")

    def test_the_first_review_is_only_the_starting_point(self):
        later = self.grow()
        for earlier_sha in (None, self.base):  # the second: a machine ledger from before these rows
            rows = self.rows(later, earlier_sha)
            self.assertEqual(len(rows), 7)
            for row in rows:
                self.assertEqual((row["measurements"]["change"], row["measurements"]["rises_in_a_row"]),
                                 ({"unavailable": code_numbers.FIRST_REVIEW}, 0))

    def test_rises_in_a_row_are_counted_and_one_review_without_a_rise_clears_them(self):
        shas, rows, seen = [self.base], self.rows(self.base), []
        for lines in (10, 5, 0, 1):
            shas.append(self.grow(lines=lines))
            rows = self.rows(shas[-1], shas[-2], rows)
            found = self.number(rows)
            seen.append((found["change"], found["rises_in_a_row"]))
        self.assertEqual(seen, [(10, 1), (5, 2), (0, 0), (1, 1)])

    def test_the_same_commit_and_an_older_one_neither_add_a_rise_nor_clear_one(self):
        later = self.grow()
        rows = self.rows(later, self.base, self.rows(self.base))
        for commit in (later, self.base):
            found = self.number(self.rows(commit, later, rows))
            self.assertEqual((found["change"], found["rises_in_a_row"]), ({"unavailable": code_numbers.NOT_NEWER}, 1))

    def test_an_earlier_commit_that_is_gone_keeps_the_rises(self):
        later = self.grow()
        rows = self.rows(later, self.base, self.rows(self.base))
        found = self.number(self.rows(later, "f" * 40, rows))
        self.assertEqual((found["count"], found["rises_in_a_row"]), (311, 1))
        self.assertIn("is not a commit here", found["change"]["unavailable"])


if __name__ == "__main__":
    unittest.main()
