"""Tests for check_move.py, run against tiny temporary git repos.

Ported from Oaklight/toolregistry, tests/test_check_move.py, commit
582dcde80e089171106d67c61090d7490a8c6c7f (MIT, see LICENSE.check_move): the same
names in the same order, for `unittest`. One of the 32 is left out,
`test_workflow_does_not_claim_a_default_shell_behaviour`: it reads a workflow file
that only the original's repo has.
"""

from __future__ import annotations

import contextlib
import io
import re
import subprocess
import sys
import tempfile
import textwrap
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
import check_move  # noqa: E402


def _git(repo: Path, *args: str) -> None:
    subprocess.run(
        ["git", "-C", str(repo), *args],
        check=True,
        capture_output=True,
    )


def _write(repo: Path, files: dict[str, str]) -> None:
    for name, body in files.items():
        path = repo / name
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(textwrap.dedent(body))


BASE = textwrap.dedent(
    """\
    import functools


    class Foo:
        @classmethod
        def make(cls, x: int) -> int:
            \"\"\"Doc.\"\"\"
            return x + 1  # comment

        def other(self):
            return 2


    def helper(a, b=1):
        return a + b
"""
)

GLUE = "\n\nclass Glue:\n    @staticmethod\n    def value():\n        return 1\n"

TWO_MODULES = "class C:\n    def m(self):\n        return {n}\n"

LIMIT_MODULE = """\
LIMIT = 3

def f():
    return LIMIT
"""


class CheckMoveTests(unittest.TestCase):
    def setUp(self):
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        self.tmp = Path(folder.name)
        self.printed = [io.StringIO(), io.StringIO()]

    def make_repo(self, before: dict[str, str], after: dict[str, str]) -> Path:
        """Commit two snapshots; the branch `base` is the first."""
        repo = self.tmp / "repo"
        repo.mkdir()
        _git(repo, "init", "-q", "-b", "main")
        _git(repo, "config", "user.email", "t@example.com")
        _git(repo, "config", "user.name", "t")
        _git(repo, "config", "commit.gpgsign", "false")
        _write(repo, before)
        _git(repo, "add", "-A")
        _git(repo, "commit", "-q", "-m", "base")
        _git(repo, "branch", "base")
        _write(repo, after)
        _git(repo, "add", "-A")
        _git(repo, "commit", "-q", "-m", "head")
        return repo

    def _main(self, argv: list[str]) -> int:
        with contextlib.redirect_stdout(self.printed[0]), contextlib.redirect_stderr(self.printed[1]):
            return check_move.main(argv)

    def _run(self, repo: Path, *extra: str) -> int:
        return self._main(["base", "HEAD", "--repo", str(repo), *extra])

    def _report(self, repo: Path):
        return check_move.run_check(str(repo), "base", "HEAD", {})

    def _taken(self, at: int) -> str:
        text, self.printed[at] = self.printed[at].getvalue(), io.StringIO()
        return text

    def out(self) -> str:
        """What was printed since the last call."""
        return self._taken(0)

    def err(self) -> str:
        return self._taken(1)

    def test_identical_move_passes(self):
        repo = self.make_repo(
            {"a.py": BASE},
            {
                "a.py": "",
                "b.py": BASE.replace("x + 1  # comment", "x + 1").replace(
                    "def helper(a, b=1):", "def helper(a,\n           b=1):"
                ),
            },
        )
        self.assertEqual(self._run(repo), 0)
        report = self._report(repo)
        self.assertGreaterEqual(len(report.moved_identical), 3)
        self.assertFalse(report.moved_with_diff)
        self.assertFalse(report.missing)

    def test_dropped_decorator_fails(self):
        repo = self.make_repo(
            {"a.py": BASE},
            {"a.py": "", "b.py": BASE.replace("    @classmethod\n", "")},
        )
        self.assertEqual(self._run(repo), 1)
        out = self.out()
        self.assertIn('MOVED-WITH-DIFF', out)
        self.assertIn('Foo.make', out)
        self.assertIn('-@classmethod', out)

    def test_changed_body_fails(self):
        repo = self.make_repo(
            {"a.py": BASE},
            {"a.py": "", "b.py": BASE.replace("return a + b", "return a - b")},
        )
        self.assertEqual(self._run(repo), 1)
        self.assertEqual([b.qual for b, _ in self._report(repo).moved_with_diff], ['helper'])

    def test_deleted_function_fails(self):
        repo = self.make_repo(
            {"a.py": BASE},
            {"a.py": BASE.replace("def helper(a, b=1):\n    return a + b\n", "")},
        )
        self.assertEqual(self._run(repo), 1)
        self.assertEqual([m.qual for m in self._report(repo).missing], ['helper'])

    def test_type_checking_stub_ignored(self):
        after = BASE + textwrap.dedent(
            """
    from typing import TYPE_CHECKING

    if TYPE_CHECKING:

        def stub(self) -> int: ...
    """
        )
        repo = self.make_repo({"a.py": BASE}, {"a.py": after})
        self.assertEqual(self._run(repo), 0)
        report = self._report(repo)
        self.assertEqual([h.qual for h in report.type_checking], ['stub'])
        self.assertFalse(report.added)

    def test_hoisted_local_import_ignored(self):
        before = """\
    def f():
        import warnings

        warnings.warn("x")
    """
        after = """\
    import warnings


    def f():
        warnings.warn("x")
    """
        repo = self.make_repo({"a.py": before}, {"a.py": after})
        self.assertEqual(self._run(repo), 0)
        self.assertEqual(len(self._report(repo).import_hoisted), 1)

    def test_removed_local_import_not_hoisted_fails(self):
        before = """\
    def f():
        import warnings

        warnings.warn("x")
    """
        after = """\
    def f():
        warnings.warn("x")
    """
        repo = self.make_repo({"a.py": before}, {"a.py": after})
        self.assertEqual(self._run(repo), 1)

    def test_allow_file_honoured(self):
        repo = self.make_repo(
            {"a.py": BASE},
            {"a.py": "", "b.py": BASE.replace("return a + b", "return a - b")},
        )
        allow = self.tmp / "allow.txt"
        allow.write_text(
            "# accepted\nb.py::helper  intentional sign change\nb.py::nothing.here  x\n"
        )
        self.assertEqual(self._run(repo, '--allow', str(allow)), 0)
        out = self.out()
        self.assertIn('allowed by b.py::helper: intentional sign change', out)
        self.assertIn('nothing.here', out)

    def test_class_split_into_mixins_matched_by_bare_name(self):
        before = """\
    class Big:
        def one(self):
            return 1

        def two(self):
            return 2
    """
        after = """\
    class _OneMixin:
        def one(self):
            return 1


    class _TwoMixin:
        def two(self):
            return 2


    class Big(_OneMixin, _TwoMixin):
        pass
    """
        repo = self.make_repo({"a.py": before}, {"a.py": after})
        self.assertEqual(self._run(repo), 0)
        report = self._report(repo)
        self.assertEqual({(b.qual, h.qual) for b, h in report.moved_identical}, {('Big.one', '_OneMixin.one'), ('Big.two', '_TwoMixin.two')})
        self.assertFalse(report.missing)
        self.assertFalse(report.moved_with_diff)

    def test_vendor_files_skipped(self):
        repo = self.make_repo(
            {"pkg/_vendor/v.py": "def f():\n    return 1\n"},
            {"pkg/_vendor/v.py": "def f():\n    return 2\n"},
        )
        self.assertEqual(self._run(repo), 0)

    def test_markdown_output(self):
        repo = self.make_repo(
            {"a.py": BASE},
            {"a.py": "", "b.py": BASE.replace("return a + b", "return a - b")},
        )
        self.assertEqual(self._run(repo, '--markdown'), 1)
        out = self.out()
        self.assertIn('### Pure-move check: FAIL', out)
        self.assertIn('| moved-with-diff | 1 |', out)
        self.assertIn('```diff', out)

    def test_bad_ref_is_usage_error(self):
        repo = self.make_repo({"a.py": BASE}, {"a.py": BASE + "\nx = 1\n"})
        self.assertEqual(self._main(['nope', 'HEAD', '--repo', str(repo)]), 2)

    def test_split_adding_decorated_helper_passes(self):
        # Moving one function and adding a `@staticmethod` helper: added never fails.
        repo = self.make_repo(
            {"a.py": "def f():\n    return 1\n"},
            {"a.py": "", "b.py": "def f():\n    return 1\n" + GLUE},
        )
        report = self._report(repo)
        self.assertEqual(report.census['staticmethod'], (0, 0))
        self.assertEqual([h.qual for h in report.added], ['Glue', 'Glue.value'])
        self.assertEqual(self._run(repo), 0)

    def test_dropped_decorator_on_moved_def_fails_census(self):
        after = BASE.replace("    @classmethod\n", "")
        repo = self.make_repo({"a.py": BASE}, {"a.py": "", "b.py": after})
        report = self._report(repo)
        self.assertEqual(report.census['classmethod'], (1, 0))
        self.assertEqual(self._run(repo), 1)
        self.assertIn('DECORATOR-CENSUS', self.out())

    def test_census_still_fails_when_the_diff_is_allowed(self):
        after = BASE.replace("    @classmethod\n", "")
        repo = self.make_repo({"a.py": BASE}, {"a.py": "", "b.py": after})
        allow = self.tmp / "allow.txt"
        allow.write_text("a.py::Foo.make  dropped classmethod\n")
        self.assertEqual(self._run(repo, '--allow', str(allow)), 1)
        out = self.out()
        self.assertIn('DECORATOR-CENSUS:', out)
        self.assertIn('allowed by a.py::Foo.make', out)
        allow.write_text("a.py::Foo.make  x\ndecorator-census:classmethod  y\n")
        self.assertEqual(self._run(repo, '--allow', str(allow)), 0)

    def test_decorator_census_mismatch_can_be_allowed(self):
        after = BASE.replace("    @classmethod\n", "    @property\n")
        repo = self.make_repo({"a.py": BASE}, {"a.py": "", "b.py": after})
        allow = self.tmp / "allow.txt"
        allow.write_text(
            "b.py::Foo.make  became a property\n"
            "decorator-census:classmethod  r\ndecorator-census:property  r\n"
        )
        self.assertEqual(self._run(repo, '--allow', str(allow)), 0)

    def test_allow_is_keyed_on_the_file(self):
        repo = self.make_repo(
            {"a.py": TWO_MODULES.format(n=1), "b.py": TWO_MODULES.format(n=1)},
            {"a.py": TWO_MODULES.format(n=2), "b.py": TWO_MODULES.format(n=3)},
        )
        allow = self.tmp / "allow.txt"
        allow.write_text("a.py::C.m  only a changes\n")
        self.assertEqual(self._run(repo, '--allow', str(allow)), 1)
        out = self.out()
        self.assertIn('MOVED-WITH-DIFF (allowed by a.py::C.m: only a changes): a.py:C.m', out)
        self.assertIn('MOVED-WITH-DIFF: b.py:C.m', out)
        allow.write_text("a.py::C.m  x\nb.py::C.m  y\n")
        self.assertEqual(self._run(repo, '--allow', str(allow)), 0)

    def test_allow_accepts_base_path_of_a_moved_def(self):
        repo = self.make_repo(
            {"a.py": TWO_MODULES.format(n=1)},
            {"a.py": "", "b.py": TWO_MODULES.format(n=2)},
        )
        allow = self.tmp / "allow.txt"
        allow.write_text("a.py::C.m  base path\n")
        self.assertEqual(self._run(repo, '--allow', str(allow)), 0)
        allow.write_text("b.py::C.m  head path\n")
        self.assertEqual(self._run(repo, '--allow', str(allow)), 0)
        allow.write_text("c.py::C.m  wrong file\n")
        self.assertEqual(self._run(repo, '--allow', str(allow)), 1)

    def test_bare_allow_entry_is_rejected(self):
        repo = self.make_repo(
            {"a.py": TWO_MODULES.format(n=1)}, {"a.py": TWO_MODULES.format(n=2)}
        )
        allow = self.tmp / "allow.txt"
        allow.write_text("C.m  legacy\n")
        self.assertEqual(self._run(repo, '--allow', str(allow)), 2)
        err = self.err()
        self.assertIn('no file path', err)
        self.assertIn('<path>::C.m', err)
        allow.write_text("undefined-global:C.m  legacy\n")
        self.assertEqual(self._run(repo, '--allow', str(allow)), 2)

    def test_markdown_shows_allow_key_with_path(self):
        repo = self.make_repo(
            {"a.py": TWO_MODULES.format(n=1)}, {"a.py": TWO_MODULES.format(n=2)}
        )
        allow = self.tmp / "allow.txt"
        allow.write_text("a.py::C.m  why\nb.py::C.m  stale\n")
        self.assertEqual(self._run(repo, '--allow', str(allow), '--markdown'), 0)
        out = self.out()
        self.assertIn('(allowed by a.py::C.m: why)', out)
        self.assertIn('Unused allow entries: `b.py::C.m`', out)

    def test_decorator_census_balanced_move_passes(self):
        repo = self.make_repo({"a.py": BASE}, {"a.py": "", "b.py": BASE})
        self.assertEqual(self._report(repo).census['classmethod'], (1, 1))
        self.assertEqual(self._run(repo), 0)

    def test_undefined_global_after_move_fails(self):
        repo = self.make_repo(
            {"a.py": LIMIT_MODULE},
            {"a.py": "LIMIT = 3\n", "b.py": "def f():\n    return LIMIT\n"},
        )
        self.assertEqual(self._run(repo), 1)
        report = self._report(repo)
        self.assertEqual([(h.qual, names) for _, h, names in report.undefined_global], [('f', ['LIMIT'])])
        self.assertIn('UNDEFINED-GLOBAL', self.out())

    def test_undefined_global_resolved_by_import_passes(self):
        repo = self.make_repo(
            {"a.py": LIMIT_MODULE},
            {
                "a.py": "LIMIT = 3\n",
                "b.py": "from a import LIMIT\n\n\ndef f():\n    return LIMIT\n",
            },
        )
        self.assertEqual(self._run(repo), 0)
        self.assertFalse(self._report(repo).undefined_global)

    def test_undefined_global_allowed(self):
        repo = self.make_repo(
            {"a.py": LIMIT_MODULE},
            {"a.py": "LIMIT = 3\n", "b.py": "def f():\n    return LIMIT\n"},
        )
        allow = self.tmp / "allow.txt"
        allow.write_text("undefined-global:b.py::f  b.py gets LIMIT injected\n")
        self.assertEqual(self._run(repo, '--allow', str(allow)), 0)

    def test_lost_logger_in_method_fails(self):
        before = (
            "import logging\n\nlogger = logging.getLogger(__name__)\n\n\n"
            "class C:\n    def m(self):\n        logger.info('x')\n"
        )
        after = "class C:\n    def m(self):\n        logger.info('x')\n"
        repo = self.make_repo({"a.py": before}, {"a.py": after})
        self.assertEqual(self._run(repo), 1)
        self.assertEqual([(h.qual, n) for _, h, n in self._report(repo).undefined_global], [('C.m', ['logger'])])

    def test_logger_name_literal_ignored(self):
        before = "import logging\n\nlogger = logging.getLogger(__name__)\n"
        after = 'import logging\n\nlogger = logging.getLogger("pkg.a")\n'
        repo = self.make_repo({"pkg/a.py": before}, {"pkg/a.py": "", "pkg/b.py": after})
        self.assertEqual(self._run(repo), 0)
        report = self._report(repo)
        self.assertEqual(len(report.logger_name), 1)
        self.assertFalse(report.moved_with_diff)
        self.assertIn('logger-name (ignored)', self.out())

    def test_logger_name_wrong_literal_fails(self):
        before = "import logging\n\nlogger = logging.getLogger(__name__)\n"
        after = 'import logging\n\nlogger = logging.getLogger("pkg.other")\n'
        repo = self.make_repo({"pkg/a.py": before}, {"pkg/a.py": "", "pkg/b.py": after})
        self.assertEqual(self._run(repo), 1)

    def test_census_ignores_type_checking_stub_decorators(self):
        stub = (
            "\n\nfrom typing import TYPE_CHECKING\n\n"
            "if TYPE_CHECKING:\n\n"
            "    class S:\n"
            "        @staticmethod\n"
            "        def s() -> int: ...\n"
        )
        repo = self.make_repo({"a.py": BASE}, {"a.py": BASE + stub})
        self.assertEqual(self._report(repo).census['staticmethod'], (0, 0))
        self.assertEqual(self._run(repo), 0)

    def _property_drop(self):
        base = "class Foo:\n    @property\n    def p(self):\n        return 1\n"
        return self.make_repo(
            {"a.py": base}, {"a.py": "", "b.py": base.replace("    @property\n", "")}
        )

    def test_printed_census_key_round_trips_through_the_allow_file(self):
        repo = self._property_drop()
        self.assertEqual(self._run(repo), 1)
        out = self.out()
        match = re.search(r"allow entry: (decorator-census:\S+)\)", out)
        self.assertTrue(match)
        allow = self.tmp / "allow.txt"
        allow.write_text(f"b.py::Foo.p  r\n{match.group(1)}  r\n")
        self.assertEqual(self._run(repo, '--allow', str(allow)), 0)
        self.assertNotIn('matches nothing', self.out())

    def test_census_allow_accepts_both_spellings(self):
        repo = self._property_drop()
        allow = self.tmp / "allow.txt"
        for entry in ("decorator-census:property", "decorator-census:@property"):
            allow.write_text(f"b.py::Foo.p  r\n{entry}  r\n")
            self.assertEqual(check_move.load_allow(str(allow))['decorator-census:property'], 'r')
            self.assertEqual(self._run(repo, '--allow', str(allow)), 0)
            self.assertNotIn('matches nothing', self.out())

    def test_unknown_census_decorator_is_reported_unused(self):
        repo = self._property_drop()
        allow = self.tmp / "allow.txt"
        allow.write_text(
            "b.py::Foo.p  r\ndecorator-census:@property  r\ndecorator-census:@nosuch  r\n"
        )
        self.assertEqual(self._run(repo, '--allow', str(allow)), 0)
        self.assertIn('allow entry matches nothing failing: decorator-census:nosuch', self.out())


if __name__ == "__main__":
    unittest.main()
