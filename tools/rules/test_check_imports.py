"""Tests for check_imports.py (harmonic-forge#2283), over scratch git repositories."""
from __future__ import annotations

import unittest
from pathlib import Path

from test_check_file_size import Scratch


class Imports(Scratch):
    script = Path(__file__).resolve().parent / "check_imports.py"

    def base(self, **files: str) -> None:
        for name, text in files.items():
            self.write(f"tools/{name}.py", text)
        self.settle()

    def assert_silent(self, *args: str) -> None:
        self.assertEqual(self.run_check(*args), (0, ""))

    def assert_fails(self, message: str, *args: str) -> str:
        code, out = self.run_check(*args)
        self.assertEqual(code, 1, out)
        self.assertIn(message, out)
        self.assertIn("rules/code-standard.md", out)
        return out


class LoadTime(Imports):
    def test_a_new_cycle_is_refused_and_the_message_shows_the_way_round(self):
        self.base(a="import b\n", b="import c\n", c="")
        self.write("tools/c.py", "import a\n")
        out = self.assert_fails("tools/c.py:1 imports tools/a.py at load time")
        self.assertIn("tools/c.py -> tools/a.py -> tools/b.py -> tools/c.py", out)
        self.assertIn("third file", out)
        self.assertEqual(out.count("[imports]"), 1, "one message for one import")

    def test_a_reason_does_not_answer_it(self):
        self.base(a="import b\n", b="")
        self.write("tools/b.py", "import a  # Import cycle: we need it\n")
        self.assert_fails("at load time")

    def test_a_cycle_that_was_there_is_not_this_change(self):
        self.base(a="import b\n", b="import a\n", c="")
        self.write("tools/b.py", "import a\nimport c\nx = 1\n")
        self.assert_silent()

    def test_an_import_with_no_way_back_passes(self):
        self.base(a="import b\n", b="", c="")
        self.write("tools/a.py", "import b\nimport c\n")
        self.assert_silent()

    def test_moving_a_cyclic_import_from_a_function_to_the_top_is_refused(self):
        self.base(a="import b\n", b="def f():\n    import a\n")
        self.write("tools/b.py", "import a\ndef f():\n    pass\n")
        self.assert_fails("tools/b.py:1 imports tools/a.py at load time")

    def test_every_way_to_write_the_import_is_seen(self):
        self.base(a="import b\n", b="")
        for text in ("import a\n", "from a import x\n", "from . import a\n", "from .a import x\n", "import tools.a\n",
                     "from tools import a\n", "from tools.a import x\n", "try:\n    import a\nexcept ImportError:\n    pass\n"):
            with self.subTest(text):
                self.write("tools/b.py", text)
                self.assert_fails("imports tools/a.py at load time")

    def test_a_name_in_another_folder_is_found_when_only_one_file_has_it(self):
        self.write("tools/x/one.py", "import two\n")
        self.write("tools/y/two.py", "")
        self.settle()
        self.write("tools/y/two.py", "import one\n")
        self.assert_fails("tools/y/two.py:1 imports tools/x/one.py")
        self.write("tools/z/one.py", "")
        self.assert_silent()

    def test_a_standard_library_name_is_not_a_file_in_another_folder(self):
        self.write("tools/x/json.py", "import two\n")
        self.write("tools/y/two.py", "")
        self.settle()
        self.write("tools/y/two.py", "import json\n")
        self.assert_silent()

    def test_an_import_for_type_checking_only_is_skipped(self):
        self.base(a="import b\n", b="")
        for test in ("TYPE_CHECKING", "typing.TYPE_CHECKING"):
            self.write("tools/b.py", f"if {test}:\n    import a\n")
            self.assert_silent()
        self.write("tools/b.py", "if TYPE_CHECKING:\n    pass\nelse:\n    import a\n")
        self.assert_fails("at load time")

    def test_a_renamed_file_keeps_its_old_cycles(self):
        body = "".join(f"x{n} = {n}\n" for n in range(20))
        self.base(a="import b\n" + body, b="import a\n")
        self.git("mv", "tools/a.py", "tools/c.py")
        self.write("tools/b.py", "import c\n")
        self.assert_silent()

    def test_scope_and_package_root(self):
        self.write("backend/app/a.py", "from app import b\n")
        self.write("backend/app/b.py", "")
        self.settle()
        self.write("backend/app/b.py", "from app.a import x\n")
        self.assert_silent()
        self.assert_fails("backend/app/b.py:1 imports backend/app/a.py at load time",
                          "--scope", "backend/app", "--package-root", "backend")


class InsideAFunction(Imports):
    def setUp(self):
        super().setUp()
        self.base(a="import b\n", b="def f():\n    return 1\n")

    def test_a_new_cycle_is_asked_about(self):
        self.write("tools/b.py", "def f():\n    import a\n    return a\n")
        self.assert_fails("tools/b.py:2 imports tools/a.py, which makes an import cycle")

    def test_a_written_reason_answers_on_the_line_or_the_one_above(self):
        for text in ("def f():\n    import a  # Import cycle: a loads b first\n",
                     "def f():\n    # Import cycle: a loads b first\n    import a\n",
                     "def f():\n    from a import (  # Import cycle: a loads b first\n        x,\n    )\n"):
            with self.subTest(text):
                self.write("tools/b.py", text)
                self.assert_silent()

    def test_an_empty_reason_does_not(self):
        for reason in ("# Import cycle:", "# Import cycle:   ", "# Import cycle: # noqa: E402"):
            with self.subTest(reason):
                self.write("tools/b.py", f"def f():\n    import a  {reason}\n")
                self.assert_fails("tools/b.py:2")

    def test_every_line_that_adds_the_edge_carries_the_reason(self):
        self.write("tools/b.py", "def f():\n    import a  # Import cycle: a loads b first\ndef g():\n    import a\n    return 2\n")
        out = self.assert_fails("tools/b.py:4 imports tools/a.py")
        self.assertNotIn("tools/b.py:2", out)

    def test_a_function_that_only_moved_is_not_asked_about(self):
        moved = "def f():\n    import a\n    return a\n"
        self.base(a="import b\nimport c\n", b=moved, c="x = 1\n")
        self.write("tools/b.py", "")
        self.write("tools/c.py", "x = 1\n" + moved)
        self.assert_silent()
        self.write("tools/c.py", "x = 1\n" + moved.replace("return a", "return a.x"))
        self.assert_fails("tools/c.py:3 imports tools/a.py")


class Reports(Imports):
    def test_a_new_file_used_only_by_the_file_it_came_from_is_reported(self):
        self.base(a="def one():\n    return 1\ndef two():\n    return 2\n", other="")
        self.write("tools/a.py", "from part import one\ndef two():\n    return 2\n")
        self.write("tools/part.py", "def one():\n    return 1\n")
        code, out = self.run_check()
        self.assertEqual((code, out.count("tools/part.py is new")), (0, 1), out)
        self.write("tools/other.py", "import part\n")
        self.assert_silent()

    def test_a_file_that_does_not_parse_is_named_and_skipped(self):
        self.base(a="import b\n", b="")
        self.write("tools/b.py", "import a\ndef (:\n")
        code, out = self.run_check()
        self.assertEqual((code, out.count("tools/b.py does not parse")), (0, 1), out)

    def test_no_base_refuses_to_answer(self):
        self.write("tools/a.py", "import a\n")
        self.commit()
        self.assertEqual(self.run_check()[0], 2)

    def test_two_named_commits_are_compared_without_the_working_tree(self):
        self.write("tools/a.py", "import b\n")
        self.write("tools/b.py", "")
        base = self.commit()
        self.write("tools/b.py", "import a\n")
        head = self.commit()
        self.write("tools/b.py", "")
        self.assert_fails("tools/b.py:1", "--base", base, "--head", head)


if __name__ == "__main__":
    unittest.main()
