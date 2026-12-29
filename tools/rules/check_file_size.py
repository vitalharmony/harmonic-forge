#!/usr/bin/env python3
"""Ask for a written size analysis when a source file passes the size threshold
(harmonic-forge#2251, R-0006).

`SIZE_THRESHOLD` is the one place the number is written. Passing it is not
forbidden: it asks for a `Size analysis:` line in the file's header. This check
tests only that the line is there; a reviewer judges what it says.

The base is compared with the working tree, so nothing is stored. A new file is
seen only once it is added to git. Source files are known by their extension, so
a script with none is not counted. No tracked source file is generated today;
when the first appears, leave it out in `counts`.

Exit codes: 0 nothing is missing, 1 a file needs an analysis, 2 there is no base
to compare with.
"""
from __future__ import annotations

import argparse
import re
import subprocess
import sys
from pathlib import Path, PurePosixPath
from typing import NamedTuple

SIZE_THRESHOLD = 300
HEADER_LINES = 40

_SOURCE = frozenset({".py", ".ts", ".tsx", ".js", ".mjs", ".sh"})
_LEFT_OUT = frozenset({"tests", "testdata", "fixtures"})
_ANALYSIS = re.compile(r"Size analysis:.*\w")
_REGULAR = frozenset({"100644", "100755"})

ASK = """\
  Write a `Size analysis:` line in the file's header (its first {header} lines). It answers two questions:
    1. What one responsibility does this file have?
    2. Why is it better kept together than split?
  "It belongs together because ..." is a complete answer.
  Removing comments is not an answer. A file split only to stay under the
  threshold is worse than one coherent file.
  The standard: rules/code-standard.md in the forge checkout."""


class NoBase(Exception):
    """There is nothing to compare with, so nothing can be said."""


class Change(NamedTuple):
    path: str
    old: int
    new: int
    explained: bool


def git(root: Path, *args: str) -> subprocess.CompletedProcess:
    return subprocess.run(["git", "-C", str(root), *args], capture_output=True, check=False)


def output(root: Path, *args: str) -> bytes:
    done = git(root, *args)
    if done.returncode:
        raise NoBase(f"git {args[0]} failed: {done.stderr.decode(errors='replace').strip()}")
    return done.stdout


def counts(path: str) -> bool:
    """Is this a source file the threshold applies to?"""
    at = PurePosixPath(path)
    if at.suffix not in _SOURCE or at.parts[0] == "scripts" or _LEFT_OUT & set(at.parts[:-1]):
        return False
    return not (at.name.startswith("test_") or at.name.endswith("_test.py") or ".test." in at.name)


def base_commit(root: Path) -> str:
    """The merge base with `origin/main`. Where that is absent (a pull request's
    checkout) or is `HEAD` itself (on `main`), `HEAD`'s first parent."""
    if git(root, "rev-parse", "--verify", "--quiet", "refs/remotes/origin/main").returncode == 0:
        found = git(root, "merge-base", "refs/remotes/origin/main", "HEAD")
        if found.returncode:
            raise NoBase("origin/main and HEAD share no history here")
        base = found.stdout.decode().strip()
        if base != output(root, "rev-parse", "HEAD").decode().strip():
            return base
    parent = git(root, "rev-parse", "--verify", "--quiet", "HEAD^1")
    if parent.returncode:
        raise NoBase("HEAD has no parent here")
    return parent.stdout.decode().strip()


def changes(root: Path, base: str, head: str | None = None) -> list[Change]:
    """Every source file that differs, with its old and new line counts. A
    renamed file is compared with its old path. The old count is 0 for a new file
    and for one the threshold did not apply to before."""
    ends = [base, head] if head else [base]
    fields = output(root, "diff", "--raw", "-M", "-z", "--no-abbrev", "--no-relative", *ends, "--")
    rows = iter(fields.decode("utf-8", "surrogateescape").split("\0"))
    found = []
    for row in rows:
        if not row:
            continue
        old_mode, new_mode, old_blob, new_blob, status = row[1:].split(" ")
        was = path = next(rows)
        if status[0] == "R":
            path = next(rows)
        if new_mode not in _REGULAR or not counts(path):
            continue
        text = output(root, "cat-file", "blob", new_blob) if head else (root / path).read_bytes()
        applied = old_mode in _REGULAR and counts(was)
        old = output(root, "cat-file", "blob", old_blob).count(b"\n") if applied else 0
        header = text.decode("utf-8", "replace").split("\n")[:HEADER_LINES]
        found.append(Change(path, old, text.count(b"\n"), any(_ANALYSIS.search(line) for line in header)))
    return found


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    parser.add_argument("--base", help="compare from this commit (with --head)")
    parser.add_argument("--head", help="compare to this commit, not to the working tree (with --base)")
    args = parser.parse_args()
    if bool(args.base) != bool(args.head):
        parser.error("--base and --head go together")
    try:
        root = Path(output(Path.cwd(), "rev-parse", "--show-toplevel").decode().strip())
        found = changes(root, args.base or base_commit(root), args.head)
    except NoBase as exc:
        print(f"[file-size] cannot compare: {exc}. Fetch more history (`git fetch --unshallow`, or "
              "`fetch-depth: 2` in CI) and run it again.", file=sys.stderr)
        return 2
    for change in found:
        if change.new > change.old > SIZE_THRESHOLD:
            print(f"[file-size] note: {change.path} grew by {change.new - change.old} lines to {change.new}")
    missing = [c for c in found if c.new > SIZE_THRESHOLD >= c.old and not c.explained]
    for change in missing:
        print(f"[file-size] {change.path} is {change.new} lines, past the size threshold of "
              f"{SIZE_THRESHOLD}, and has no size analysis.\n{ASK.format(header=HEADER_LINES)}", file=sys.stderr)
    return 1 if missing else 0


if __name__ == "__main__":
    sys.exit(main())
