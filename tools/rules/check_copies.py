#!/usr/bin/env python3
"""Ask about a block of code that this change copied (harmonic-forge#2284).
Python, TypeScript and JavaScript.

    python3 tools/rules/check_copies.py [--root DIR] [--scope DIR]...

The finder is cleat's duplication check, kept in `third_party/cleat/`. It compares
lines of code with their spacing collapsed, and a copy is six or more of them in a
row. A moved file, a moved block and an edit to a copy that was already there are
not new copies. This file adds the answer that cleat has no way to take.

A copy passes once a comment `Copied on purpose: <reason>` stands on one of its
lines or on the line above it, beside either place. This change has to add that
line, so a reason that was already in the repo does not count. A reason pasted in
with the copied block does count, and the reviewer judges it.

What it cannot see: a copy with a name changed at least once in every six lines of
code, a copy shorter than six lines, a shell script, a test, and a copy whose twin
is outside the scope.

Unlike the other three checks, it reads files not yet added to git. It reads the
working tree and never a commit, so `--head` can only name the commit that is
checked out, with nothing changed on top of it.

Exit codes are those of `check_file_size.py`. A read that would miss a changed file
exits 2, never 0.
"""
from __future__ import annotations

import argparse
import importlib
import os
import re
import sys
from pathlib import Path
from types import ModuleType, SimpleNamespace

import check_file_size as size

CLEAT = Path(__file__).resolve().parents[2] / "third_party" / "cleat"
MIN_LINES = 6
_LANGUAGES = ("python", "typescript")
_SKIP_DIRS = ("tests", "test", "__tests__", "fixtures", "testdata", "e2e", "node_modules")
_SKIP_FILES = ("test_*", "*_test.py", "*.test.*", "*.spec.*", "*.d.ts", "*generated*")
_REASON = re.compile(r"(?:#|//)\s*Copied on purpose:(?:(?!#|//).)*[^\W\d_]{3}")

ASK = f"""\
  A real fix is one shared function that both places call, or a central service where one fits.
  If the copy has to stay, write `# Copied on purpose: <reason>` (`//` in TypeScript and JavaScript)
  inside the new copy or on the line above it.
{size.STANDARD}"""

Lines = dict[str, set[int]]  # the lines this change added, by file


def load_cleat() -> ModuleType:
    if str(CLEAT) not in sys.path:
        sys.path.append(str(CLEAT))
    return importlib.import_module("check-duplication")


def commit_id(root: Path, name: str) -> str:
    found = size.git(root, "rev-parse", "--verify", "--quiet", f"{name}^{{commit}}")
    if found.returncode:
        raise size.NoBase(f"{name} is not a commit here")
    return found.stdout.decode().strip()


def require_checked_out(root: Path, head: str) -> None:
    if commit_id(root, head) != commit_id(root, "HEAD"):
        raise size.NoBase(f"this check reads the working tree, and {head} is not checked out. Check it out first")
    if size.output(root, "status", "--porcelain", "--untracked-files=normal"):
        raise size.NoBase(f"this check reads the working tree, and it holds changes that {head} does not. "
                          f"Check out {head} with nothing changed first")


def source_files(cleat: ModuleType, root: Path, scopes: list[str]) -> dict[str, str]:
    """Every file to compare: its path in the repo, and its full path."""
    paths = cleat.patterns.files([str(root / scope) for scope in scopes], cleat.languages.suffixes(_LANGUAGES),
                                 _SKIP_DIRS, _SKIP_FILES, str(root))
    return {os.path.relpath(path, root): path for path in paths}


def edited_files(root: Path, base: str) -> set[str]:
    """Every file with a line added or removed, and every file not yet in git.
    `size.changed_files` leaves out some of the files this check compares."""
    rows = iter(size.output(root, "diff", "--numstat", "-M", "-z", "--no-relative", base, "--").split(b"\0"))
    found = set(size.output(root, "ls-files", "--others", "--exclude-standard", "-z").split(b"\0"))
    for row in filter(None, rows):
        added, removed, path = row.split(b"\t", 2)
        if not path:  # a renamed file: its old path and its new one follow
            next(rows)
            path = next(rows)
        if (added, removed) != (b"0", b"0"):
            found.add(path)
    return {os.fsdecode(path) for path in found}


def added_lines(cleat: ModuleType, root: Path, base: str, sources: dict[str, str]) -> Lines:
    """cleat's own list of the lines this change added, once it is known to be whole.
    cleat leaves out a file whose name git quotes, and every file under some git settings."""
    edited = edited_files(root, base)
    lines = cleat.changed.changed_lines(str(root), base)
    missed = sorted(edited & sources.keys() - lines.keys())
    if missed:
        names = ", ".join(missed).encode("utf-8", "backslashreplace").decode()
        raise size.NoBase(f"cleat cannot read what changed in {names}. A file name that is not plain ASCII "
                          "and the git setting diff.mnemonicPrefix can each cause this")
    return lines


def explained(copy: tuple[str, int, int], root: Path, added: Lines) -> bool:
    """Is there a reason, on a line this change added, in the copy or right above it?"""
    path, first, last = copy
    text = (root / path).read_text(encoding="utf-8", errors="replace").split("\n")
    return any(number in added.get(path, ()) and _REASON.search(text[number - 1])
               for number in range(max(first - 1, 1), last + 1))


def new_copies(root: Path, base: str, scopes: list[str]) -> list[str]:
    """Each new copy that has no reason, as the two places that hold it."""
    cleat = load_cleat()
    try:
        sources = source_files(cleat, root, scopes)
        added = added_lines(cleat, root, base, sources)
        found = cleat.duplication.find(sources.values(), str(root), MIN_LINES)
        copies, _ = cleat.judge_changed(found, SimpleNamespace(root=str(root)), base)
        return [" and ".join("{}:{}-{}".format(*place) for place in copy.locations) for copy in copies
                if not any(explained(place, root, added) for place in copy.locations)]
    except cleat.changed.ChangedError as exc:
        raise size.NoBase(str(exc)) from exc
    except UnicodeDecodeError as exc:
        raise size.NoBase("the change holds text that is not UTF-8, which cleat cannot read") from exc
    except OSError as exc:
        raise size.NoBase(f"cannot read {exc.filename}: {exc.strerror}") from exc


def judge(root: Path, base: str, args: argparse.Namespace) -> size.Verdict:
    if args.head:
        require_checked_out(root, args.head)
    copies = new_copies(root, commit_id(root, base), args.scope or ["tools"])
    if not copies:
        return size.Verdict([], [], [])
    places = "\n    ".join(["this change copies code that is already here, or adds it twice:", *copies])
    return size.Verdict([], [f"{places}\n{ASK}"], [])


def options(parser: argparse.ArgumentParser) -> None:
    parser.add_argument("--scope", action="append", help="a folder whose files are compared (repeatable; default: tools)")


if __name__ == "__main__":
    sys.exit(size.run("copies", __doc__, judge, options))
