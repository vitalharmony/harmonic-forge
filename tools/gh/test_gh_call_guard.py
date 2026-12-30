"""A real `gh` call from a gh_issue test fails that test.

`gh_issue.py` writes to GitHub. Its tests replace the call that would reach it,
by name, and a patch on a name the code no longer looks up does nothing: the
test still passes, and the real `gh` runs. This guard is the backstop. A test
module turns it on with

    from test_gh_call_guard import setUpModule  # noqa: F401

or by calling `test_gh_call_guard.setUpModule()` from its own `setUpModule`.

It covers this process only. A `gh` started by a script the test spawns is not
seen; `tools/run_tests.py` and the spawning test own that case.
"""
from __future__ import annotations

import shlex
import subprocess
import unittest
from pathlib import Path
from unittest.mock import patch

#: The names the GitHub CLI and this repo's wrappers over it run under.
GH_PROGRAMS = frozenset({"gh", "gh_shim", "gh-as", "gha"})


class UnfakedGhCall(BaseException):
    """Not an `Exception`: the filing code contains a failed step with
    `except Exception`, which would turn a real call into one more printed line."""


def _program(args) -> str:
    if isinstance(args, bytes):
        args = args.decode(errors="replace")
    if isinstance(args, str):
        words = shlex.split(args) or [""]
    elif isinstance(args, (list, tuple)):
        words = [str(a) for a in args] or [""]
    else:
        words = [str(args)]
    return Path(words[0]).name


_REAL_INIT = subprocess.Popen.__init__


def _guarded_init(self, args, *rest, **kwargs):
    if _program(args) in GH_PROGRAMS:
        self.returncode = 1  # `Popen.__del__` reads it on this half-built object
        self._child_created = False
        raise UnfakedGhCall(f"a gh_issue test reached the real gh: {args!r}")
    _REAL_INIT(self, args, *rest, **kwargs)


def guard():
    """The guard as a context manager, for one class or one test."""
    return patch.object(subprocess.Popen, "__init__", _guarded_init)


def setUpModule() -> None:
    unittest.enterModuleContext(guard())


class TheGuardItself(unittest.TestCase):
    def test_a_real_gh_call_from_gh_issue_is_stopped(self):
        import gh_issue
        with self.assertRaises(UnfakedGhCall):
            gh_issue._run(["gh", "--version"])

    def test_every_spelling_of_the_program_is_stopped(self):
        for args in (["gh", "--version"], ("/usr/bin/gh", "--version"), "gh --version",
                     [Path("/x/gh_shim")], ["gh-as", "vitalharmony"]):
            with self.subTest(args=args), self.assertRaises(UnfakedGhCall):
                subprocess.run(args, check=False)

    def test_code_that_contains_a_failed_step_cannot_hide_it(self):
        import gh_issue
        unfinished: list[str] = []
        with self.assertRaises(UnfakedGhCall):
            gh_issue._contained(unfinished, "step", "repair", gh_issue._run, ["gh", "--version"])

    def test_other_programs_still_run(self):
        self.assertEqual(subprocess.run(["true"], check=False).returncode, 0)


if __name__ == "__main__":
    unittest.main()
