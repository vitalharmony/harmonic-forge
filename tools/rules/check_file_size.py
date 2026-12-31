#!/usr/bin/env python3
"""Ask for a written size analysis when a source file or a Python function passes
its size threshold (harmonic-forge#2251, #2283, R-0006).

`SIZE_THRESHOLD` and `FUNCTION_THRESHOLD` are the one place each number is
written. Passing one is not forbidden: it asks for a `Size analysis:` line, in
the file's header or in the function's own docstring. This check tests only that
the line is there; a reviewer judges what it says.

A function's length runs from its first statement after the docstring to its last
line. A function that moved or was renamed is compared with its old self, so only
a new one, or one that crosses the threshold, is asked about.

Two things are reported and never fail: growth past a threshold, and comments cut
from a file that ends just under the file threshold.

The base is compared with the working tree, so nothing is stored. A new file is
seen only once it is added to git. Source files are known by their extension, so
a script with none is not counted. No tracked source file is generated today;
when the first appears, leave it out in `counts`.

`check_imports.py`, `check_bypasses.py` and `check_copies.py` use this file's base and
its command line, so all four answer the same way. The first two also use its list of
changed files.

Size analysis: it has one responsibility, to say what a change made bigger. It is
better kept together because the two size rules and the other three checks must agree
on what changed, and the code that reads the change is only useful to them.

Exit codes: 0 nothing is missing, 1 something is asked or refused, 2 there is no
base to compare with.
"""
from __future__ import annotations

import argparse
import ast
import re
import subprocess
import sys
import warnings
from pathlib import Path, PurePosixPath
from typing import Callable, NamedTuple

import check_log

SIZE_THRESHOLD = 300
FUNCTION_THRESHOLD = 100
HEADER_LINES = 40
#: A file that ends in this range and lost this many comment lines is reported.
_JUST_UNDER = range(250, SIZE_THRESHOLD + 1)
_COMMENTS_CUT = 5

_SOURCE = frozenset({".py", ".ts", ".tsx", ".js", ".mjs", ".sh"})
_LEFT_OUT = frozenset({"tests", "testdata", "fixtures"})
_ANALYSIS = re.compile(r"Size analysis:.*\w")
_REGULAR = frozenset({"100644", "100755"})
_FUNCTION = (ast.FunctionDef, ast.AsyncFunctionDef)

STANDARD = "  The standard: rules/code-standard.md in the forge checkout."
ASK = f"""\
  Write a `Size analysis:` line in the file's header (its first {HEADER_LINES} lines). It answers two questions:
    1. What one responsibility does this file have?
    2. Why is it better kept together than split?
  "It belongs together because ..." is a complete answer.
  Removing comments is not an answer. A file split only to stay under the
  threshold is worse than one coherent file.
{STANDARD}"""
ASK_FUNCTION = f"""\
  A real fix gives each step that has its own job its own function, with a name that
  says what the step does. Cutting the function at an arbitrary line is worse than leaving it whole.
  If it is one job, write a `Size analysis:` line in the function's docstring that says why
  it is better kept together.
{STANDARD}"""


class NoBase(Exception):
    """There is nothing to compare with, so nothing can be said."""


class File(NamedTuple):
    """One changed file. `was` and `before` are None when it is new, or when the
    checks did not apply to it before; `path` and `after` when it is gone."""
    was: str | None
    path: str | None
    before: bytes | None
    after: bytes | None


class Function(NamedTuple):
    name: str
    line: int
    length: int
    node: ast.FunctionDef | ast.AsyncFunctionDef


class Verdict(NamedTuple):
    """What a check found. Notes never fail; an ask can be answered; a refusal cannot."""
    notes: list[str]
    asked: list[str]
    refused: list[str]


def git(root: Path, *args: str, feed: bytes | None = None) -> subprocess.CompletedProcess:
    return subprocess.run(["git", "-C", str(root), *args], input=feed, capture_output=True, check=False)


def output(root: Path, *args: str, feed: bytes | None = None) -> bytes:
    done = git(root, *args, feed=feed)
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


def changed_files(root: Path, base: str, head: str | None = None) -> list[File]:
    """Every source file that differs, deleted ones included. A renamed file is
    paired with its old path."""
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
        before = after = None
        if old_mode in _REGULAR and counts(was):
            before = output(root, "cat-file", "blob", old_blob)
        if new_mode in _REGULAR and counts(path):
            after = output(root, "cat-file", "blob", new_blob) if head else (root / path).read_bytes()
        if before is not None or after is not None:
            found.append(File(None if before is None else was, None if after is None else path, before, after))
    return found


def parsed(text: bytes) -> ast.Module | None:
    """The syntax tree, or None for a file that does not parse."""
    try:
        with warnings.catch_warnings():
            warnings.simplefilter("ignore")
            return ast.parse(text)
    except (SyntaxError, ValueError, RecursionError, MemoryError):
        return None


def unparsed(path: str) -> str:
    return f"note: {path} does not parse here or at the base, so it was skipped"


def _statements(node: ast.AST) -> list[ast.stmt]:
    """A function's body without its docstring."""
    return node.body[1:] if ast.get_docstring(node, clean=False) is not None else node.body


def body_key(node: ast.AST) -> str | None:
    """The same text for two functions with the same body, wherever they are.
    None when the body nests too deep to compare."""
    try:
        return "\n".join(ast.dump(statement) for statement in _statements(node))
    except RecursionError:
        return None


def _length(node: ast.AST) -> int:
    body = _statements(node)
    if not body:
        return 0
    first = min([body[0].lineno, *(mark.lineno for mark in getattr(body[0], "decorator_list", []))])
    return node.end_lineno - first + 1


def functions(tree: ast.Module) -> dict[str, Function]:
    """Every function by its qualified name, methods and nested ones included.
    The second function of one name is `name#2`."""
    found: dict[str, Function] = {}
    waiting = [(child, "") for child in reversed(tree.body)]
    while waiting:
        node, prefix = waiting.pop()
        if isinstance(node, (*_FUNCTION, ast.ClassDef)):
            name = key = prefix + node.name
            if isinstance(node, _FUNCTION):
                number = 1
                while key in found:
                    number += 1
                    key = f"{name}#{number}"
                found[key] = Function(name, node.lineno, _length(node), node)
            prefix = f"{name}."
        waiting += [(child, prefix) for child in reversed(list(ast.iter_child_nodes(node)))]
    return found


def judge_files(files: list[File], verdict: Verdict) -> None:
    for file in files:
        if file.after is None:
            continue
        new, old = file.after.count(b"\n"), (file.before or b"").count(b"\n")
        header = file.after.decode("utf-8", "replace").split("\n")[:HEADER_LINES]
        if new > old > SIZE_THRESHOLD:
            verdict.notes.append(f"note: {file.path} grew by {new - old} lines to {new}")
        if new > SIZE_THRESHOLD >= old and not any(_ANALYSIS.search(line) for line in header):
            verdict.asked.append(f"{file.path} is {new} lines, past the size threshold of "
                                 f"{SIZE_THRESHOLD}, and has no size analysis.\n{ASK}")
        cut = _comment_lines(file.was, file.before) - _comment_lines(file.path, file.after)
        if new in _JUST_UNDER and cut >= _COMMENTS_CUT:
            verdict.notes.append(f"note: {file.path} lost {cut} comment lines and ends at {new} lines, just "
                                 "under the size threshold. Removing comments is not a way to stay under it")


def _comment_lines(path: str | None, text: bytes | None) -> int:
    if path is None or text is None:
        return 0
    marks = ("#",) if path.endswith((".py", ".sh")) else ("//", "/*", "*")
    return sum(line.strip().startswith(marks) for line in text.decode("utf-8", "replace").split("\n"))


def judge_functions(files: list[File], verdict: Verdict) -> None:
    pairs = []
    for file in files:
        if not (file.path or file.was).endswith(".py"):
            continue
        trees = [None if text is None else parsed(text) for text in (file.before, file.after)]
        if any(tree is None and text is not None for tree, text in zip(trees, (file.before, file.after))):
            verdict.notes.append(unparsed(file.path or file.was))
            continue
        pairs.append((file.path, *({} if tree is None else functions(tree) for tree in trees)))
    lost: dict[str, int] = {}  # names a file no longer has: where a moved function came from
    for _, before, after in pairs:
        for key in before.keys() - after.keys():
            lost[key] = max(before[key].length, lost.get(key, 0))
    bodies = {body_key(one.node): one.length for _, before, _ in pairs for one in before.values()
              if one.length > FUNCTION_THRESHOLD}
    bodies.pop(None, None)
    for path, before, after in pairs:
        for key, now in after.items():
            if now.length <= FUNCTION_THRESHOLD:
                continue
            old = before[key].length if key in before else lost.get(key) or bodies.get(body_key(now.node), 0)
            if old > FUNCTION_THRESHOLD:
                if now.length > old:
                    verdict.notes.append(f"note: {path}:{now.line} function {now.name} grew by "
                                         f"{now.length - old} lines to {now.length}")
            elif not _ANALYSIS.search(ast.get_docstring(now.node, clean=False) or ""):
                verdict.asked.append(f"{path}:{now.line} function {now.name} is {now.length} lines, past the "
                                     f"threshold of {FUNCTION_THRESHOLD}, and has no size analysis.\n{ASK_FUNCTION}")


def judge(root: Path, base: str, args: argparse.Namespace) -> Verdict:
    files, verdict = changed_files(root, base, args.head), Verdict([], [], [])
    judge_files(files, verdict)
    judge_functions(files, verdict)
    return verdict


def run(check: str, doc: str, judge: Callable[[Path, str, argparse.Namespace], Verdict],
        options: Callable[[argparse.ArgumentParser], None] | None = None) -> int:
    """One check's command line, its printed answer, its log line and its exit code."""
    parser = argparse.ArgumentParser(description=doc.split("\n\n")[0])
    parser.add_argument("--root", type=Path, default=Path.cwd(), help="the checkout to check (default: this one)")
    parser.add_argument("--base", help="compare from this commit (with --head)")
    parser.add_argument("--head", help="compare to this commit, not to the working tree (with --base)")
    if options:
        options(parser)
    args = parser.parse_args()
    if bool(args.base) != bool(args.head):
        parser.error("--base and --head go together")
    try:
        root = Path(output(args.root, "rev-parse", "--show-toplevel").decode().strip())
        verdict = judge(root, args.base or base_commit(root), args)
    except NoBase as exc:
        print(f"[{check}] cannot compare: {exc}. Fetch more history (`git fetch --unshallow`, or "
              "`fetch-depth: 2` in CI) and run it again.", file=sys.stderr)
        return 2
    for note in verdict.notes:
        print(f"[{check}] {note}")
    for message in verdict.refused + verdict.asked:
        print(f"[{check}] {message}", file=sys.stderr)
    if not verdict.refused and not verdict.asked:
        return 0
    check_log.record(check, root, "refused" if verdict.refused else "asked")
    return 1


if __name__ == "__main__":
    sys.exit(run("file-size", __doc__, judge))
