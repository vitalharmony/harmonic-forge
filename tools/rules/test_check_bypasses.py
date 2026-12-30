"""Tests for check_bypasses.py (harmonic-forge#2283), over scratch git repositories."""
from __future__ import annotations

import unittest
from pathlib import Path

import check_bypasses
from test_check_file_size import Scratch

PYTHON = ("type: ignore", "type: ignore[arg-type]", "noqa", "noqa: E402", "noqa: E402,F401", "noqa:E402, F401", "ruff: noqa",
          "ruff: noqa: F401", "mypy: ignore-errors", "pragma: no cover", "nosec", "nosec B603", "nosec B603, B607",
          "nosemgrep", "nosemgrep: a.b.some-rule")
SCRIPT = ("// eslint-disable-line", "// eslint-disable-next-line no-console", "/* eslint-disable */",
          "/* eslint-disable no-alert, no-console */", "// @ts-ignore", "// @ts-expect-error", "// @ts-nocheck",
          "// nosemgrep: some-rule")


class Reasons(unittest.TestCase):
    def bare(self, path: str, text: str) -> int:
        return len(check_bypasses.bare_marks(path, text.encode()))

    def test_every_python_mark_is_bare_alone_and_not_with_a_reason(self):
        for mark in PYTHON:
            with self.subTest(mark):
                self.assertEqual(self.bare("a.py", f"x = 1  # {mark}\n"), 1)
                self.assertEqual(self.bare("a.py", f"x = 1  # {mark}  # path set above\n"), 0)
                self.assertEqual(self.bare("a.py", f"x = 1  # {mark} -- path set above\n"), 0)

    def test_every_script_mark_is_bare_alone_and_not_with_a_reason(self):
        for mark in SCRIPT:
            with self.subTest(mark):
                self.assertEqual(self.bare("a.ts", mark + "\n"), 1)
                close = " */" if mark.endswith("*/") else ""
                self.assertEqual(self.bare("a.ts", mark.removesuffix(" */") + f" -- the command's own output{close}\n"), 0)

    def test_an_eslint_reason_follows_two_dashes(self):
        self.assertEqual(self.bare("a.ts", "// eslint-disable-line no-console because it prints\n"), 1)

    def test_another_mark_is_not_a_reason(self):
        self.assertEqual(self.bare("a.py", "x = 1  # type: ignore  # noqa: E501\n"), 2)
        self.assertEqual(self.bare("a.py", "x = 1  # type: ignore  # noqa: E501  the stub is wrong\n"), 0)

    def test_a_reason_has_three_letters_in_a_row(self):
        self.assertEqual(self.bare("a.py", "x = 1  # noqa: E402  (#1307)\n"), 1)
        self.assertEqual(self.bare("a.py", "x = 1  # noqa: E402  ok 12\n"), 1)

    def test_a_mark_in_a_python_string_or_in_a_sentence_is_text(self):
        self.assertEqual(self.bare("a.py", 'x = "# noqa: E402"\ny = """\n# type: ignore\n"""\n'), 0)
        self.assertEqual(self.bare("a.py", "# The noqa here was removed.\n"), 0)

    def test_a_python_file_that_does_not_parse_has_no_answer(self):
        self.assertIsNone(check_bypasses.bare_marks("a.py", b"def (:\n"))


class Changes(Scratch):
    script = Path(__file__).resolve().parent / "check_bypasses.py"

    def setUp(self):
        super().setUp()
        self.write("tools/a.py", "import b  # noqa: E402\nx = 1\n")
        self.write("tools/b.py", "y = 1\n")
        self.settle()

    def assert_silent(self) -> None:
        self.assertEqual(self.run_check(), (0, ""))

    def assert_refuses(self, message: str) -> None:
        code, out = self.run_check()
        self.assertEqual((code, out.count("switches a check off")), (1, 1), out)
        self.assertIn(message, out)
        self.assertIn("rules/code-standard.md", out)

    def test_an_added_bare_mark_is_refused_and_a_reason_passes(self):
        self.write("tools/b.py", "y = 1  # type: ignore\n")
        self.assert_refuses("tools/b.py:1 switches a check off with no reason: type: ignore")
        self.write("tools/b.py", "y = 1  # type: ignore  the stub is wrong\n")
        self.assert_silent()

    def test_a_typescript_mark_is_refused(self):
        self.write("ui/a.ts", "// @ts-ignore\nf()\n")
        self.assert_refuses("ui/a.ts:1")

    def test_a_line_that_moved_to_another_file_passes(self):
        self.write("tools/a.py", "x = 1\n")
        self.write("tools/b.py", "def f():\n    import b  # noqa: E402\n")
        self.assert_silent()

    def test_an_edited_line_that_already_had_its_mark_passes(self):
        self.write("tools/a.py", "import b, c  # noqa: E402\nx = 1\n")
        self.assert_silent()

    def test_the_same_mark_added_to_another_file_is_new(self):
        self.write("tools/a.py", "x = 1\n")
        self.write("tools/b.py", "import z  # noqa: E402\n")
        self.assert_refuses("tools/b.py:1")

    def test_one_removed_mark_excuses_one_added_mark(self):
        self.write("tools/a.py", "import c  # noqa: E402\nimport d  # noqa: E402\n")
        self.assert_refuses("tools/a.py:2")

    def test_a_copy_is_new(self):
        self.write("tools/b.py", "import b  # noqa: E402\n")
        self.assert_refuses("tools/b.py:1")

    def test_a_renamed_file_passes(self):
        self.git("mv", "tools/a.py", "tools/c.py")
        self.assert_silent()

    def test_tests_are_left_out(self):
        self.write("tools/test_a.py", "import b  # noqa: E402\n")
        self.assert_silent()

    def test_a_file_that_does_not_parse_is_named_and_skipped(self):
        self.write("tools/b.py", "def (:  # noqa\n")
        code, out = self.run_check()
        self.assertEqual((code, out.count("tools/b.py does not parse")), (0, 1), out)


if __name__ == "__main__":
    unittest.main()
