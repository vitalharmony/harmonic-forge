#!/usr/bin/env python3
"""Refuse a check that is switched off with no written reason (harmonic-forge#2283).

A mark such as `# noqa: E402` or `// @ts-ignore` needs a reason after it: at least
three letters in a row, once the mark, its codes and every other mark are taken
away. For `eslint-disable` the reason follows `--`, as ESLint writes it.

Only a mark that this change adds is refused. A line that moved, or an edited line
that already had its mark, is not.

Python is read by its comments, so a mark inside a string is only text. TypeScript
and JavaScript are matched line by line and not lexed, so a mark inside a string
counts there, and a reason has to be on the mark's own line. Shell is not read.

Exit codes are those of `check_file_size.py`.
"""
from __future__ import annotations

import argparse
import io
import re
import sys
import tokenize
from collections import Counter
from pathlib import Path
from typing import Callable, Iterator, NamedTuple

import check_file_size as size

_NOSEMGREP = r"nosemgrep(?:\s*:\s*[\w.-]+(?:\s*,\s*[\w.-]+)*)?"
_CODES = r"[A-Z]+\d+(?:[,\s]+[A-Z]+\d+)*"
#: Each mark as its tool reads it: straight after the `#`, with its codes.
_PYTHON = re.compile(
    rf"#\s*(?P<mark>type:\s*ignore(?:\s*\[[^\]]*\])?|(?:ruff:\s*)?noqa\b(?:\s*:?\s*{_CODES})?"
    r"|mypy:\s*ignore-errors|pragma:?\s*no\s*cover"
    rf"|nosec\b(?:\s*:?\s*(?:B\d+|[a-z]+(?:_[a-z\d]+)+)(?:[,\s]+(?:B\d+|[a-z]+(?:_[a-z\d]+)+))*)?|{_NOSEMGREP})",
    re.IGNORECASE)
_SCRIPT = re.compile(
    r"(?P<mark>eslint-disable(?:-next-line|-line)?\b(?:(?!--|\*/).)*"
    rf"|@ts-(?:ignore|expect-error|nocheck)\b|{_NOSEMGREP})")
_LETTERS = re.compile(r"[^\W\d_]{3}")

REFUSE = f"""\
  A real fix corrects what the check found and takes the mark away.
  If the check is wrong here, say why after the mark, on the same line:
    # noqa: E402  the path is set on the line above
    // eslint-disable-next-line no-console -- this is the command's own output
{size.STANDARD}"""


class Mark(NamedTuple):
    text: str  # the whole line, trimmed
    mark: str  # the mark with its codes
    line: int


def _comments(text: bytes) -> Iterator[tuple[int, str, str]]:
    for token in tokenize.tokenize(io.BytesIO(text).readline):
        if token.type == tokenize.COMMENT:
            yield token.start[0], token.string, token.line


def _rows(path: str, text: bytes) -> list[tuple[int, str, str]] | None:
    """(line number, where a mark may be, the whole line), or None when Python does not parse."""
    if not path.endswith(".py"):
        return [(number, line, line) for number, line in enumerate(text.decode("utf-8", "replace").split("\n"), 1)]
    if size.parsed(text) is None:
        return None
    try:
        return list(_comments(text))
    except (tokenize.TokenError, SyntaxError):
        return None


def bare_marks(path: str, text: bytes) -> list[Mark] | None:
    """Every mark with no reason, or None for a file that does not parse."""
    rows, pattern = _rows(path, text), _PYTHON if path.endswith(".py") else _SCRIPT
    if rows is None:
        return None
    found = []
    for number, where, line in rows:
        for match in pattern.finditer(where):
            mark, after = match["mark"].strip(), where[match.end():].split("*/")[0]
            if mark.startswith("eslint-disable") and not after.startswith("--"):
                after = ""
            if not _LETTERS.search(pattern.sub("", after)):
                found.append(Mark(line.strip(), " ".join(mark.split()), number))
    return found


def _whole(mark: Mark) -> tuple[str, str]:
    return mark.text, mark.mark


def _pair(marks: list[Mark], spare: Counter, key: Callable[[Mark], object] = _whole) -> tuple[list[Mark], list[Mark]]:
    """(paired, left): each mark takes one of the same key out of `spare`, which shrinks."""
    paired, left = [], []
    for mark in marks:
        if spare[key(mark)] > 0:
            spare[key(mark)] -= 1
            paired.append(mark)
        else:
            left.append(mark)
    return paired, left


def judge(root: Path, base: str, args: argparse.Namespace) -> size.Verdict:
    verdict = size.Verdict([], [], [])
    changes: list[tuple[str, list[Mark], list[Mark]]] = []
    for file in size.changed_files(root, base, args.head):
        if (file.path or file.was).endswith(".sh"):
            continue
        before = [] if file.before is None else bare_marks(file.was, file.before)
        after = [] if file.after is None else bare_marks(file.path, file.after)
        if before is None or after is None:
            verdict.notes.append(size.unparsed(file.path or file.was))
            continue
        changes.append((file.path, _pair(after, Counter(map(_whole, before)))[1],
                        _pair(before, Counter(map(_whole, after)))[1]))
    # A whole line first, anywhere in the change; then the same mark in the same file.
    removed = Counter(_whole(mark) for _, _, gone in changes for mark in gone)
    changes = [(path, _pair(added, removed)[1], gone) for path, added, gone in changes]
    for path, added, gone in changes:
        unused = Counter(mark.mark for mark in _pair(gone, removed)[0])
        for mark in _pair(added, unused, lambda one: one.mark)[1]:
            verdict.refused.append(f"{path}:{mark.line} switches a check off with no reason: {mark.mark}\n{REFUSE}")
    return verdict


if __name__ == "__main__":
    sys.exit(size.run("bypasses", __doc__, judge))
