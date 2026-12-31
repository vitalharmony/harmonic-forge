#!/usr/bin/env python3
"""Seven numbers about one repo's code at one commit, and how each changed since
an earlier one (harmonic-forge#2285).

    python3 tools/release_review/code_numbers.py --root <checkout> [--at <commit>]
        [--since <commit>] [--scope <dir>]... [--package-root <dir>]

Both commits are counted in the same run, by the code the checks in `tools/rules`
use, so a changed threshold moves both and never looks like a rise. Files come from
git objects: the working folder is never read, and an uncommitted edit counts nowhere.

- `biggest_file`: the lines of the longest source file, which is always named.
- `files_over`, `functions_over`: past `check_file_size`'s two thresholds.
- `copied_blocks`: pairs of copies, as `check_copies`' finder reports them.
- `imports_on_a_cycle`: one file importing another, on any import cycle.
- `reasons`: lines with `Size analysis:`, `Import cycle:` or `Copied on purpose:`.
- `bypasses`: every mark `check_bypasses` knows, with a reason or without one.

Copies and imports are read only in the folders that hold a repo's code (`SCOPES`).
What could not be counted is `{"unavailable": "<reason>"}`, never a zero.

Exit 0 when it printed, 2 when `--root` or `--at` cannot be read.
"""
from __future__ import annotations

import argparse
import io
import os
import sys
import tempfile
from collections import Counter
from pathlib import Path, PurePosixPath
from typing import NamedTuple

sys.path.insert(0, str(Path(__file__).resolve().parent))
import measure  # it puts tools/rules on the path
import check_bypasses as bypasses
import check_copies as copies
import check_file_size as size
import check_imports as imports
import check_log

NUMBERS = ("biggest_file", "files_over", "functions_over", "copied_blocks", "imports_on_a_cycle",
           "reasons", "bypasses")
NEED_PYTHON = ("functions_over", "imports_on_a_cycle", "bypasses")
#: By the repo's own name: the folders its code is in, and where dotted module names start.
SCOPES = {"harmonic-forge": (["tools"], "."), "hrse": (["backend", "frontend/src"], "backend")}
FIRST_REVIEW = "first review: this is the starting point"
NOT_NEWER = "this commit is not newer than the last review's"
NAMED = 3
_REASONS = (size._ANALYSIS, imports._REASON, copies._REASON)


class Count(NamedTuple):
    total: int
    files: dict[str, int]  # how much of it each file holds


Counts = dict[str, "Count | str"]  # a string says why there is no count


def _per_file(files: dict[str, int]) -> Count:
    return Count(sum(files.values()), files)


def texts_at(root: Path, commit: str) -> dict[str, bytes]:
    """Every regular source file the checks count, at `commit`."""
    blobs = {}
    for entry in filter(None, size.output(root, "ls-tree", "-r", "-z", "--full-tree", commit).split(b"\0")):
        facts, name = entry.split(b"\t", 1)
        mode, _, blob = facts.split()
        if mode.decode() in size._REGULAR and size.counts(path := os.fsdecode(name)):
            blobs[path] = blob
    answers = size.output(root, "cat-file", "--batch", feed=b"".join(blob + b"\n" for blob in blobs.values()))
    texts, reader = {}, io.BytesIO(answers)
    for path in blobs:  # `<blob> blob <size>`, a newline, the text, a newline
        texts[path] = reader.read(int(reader.readline().split()[2]))
        reader.read(1)
    return texts


def _marks(path: str, text: bytes) -> int:
    if path.endswith(".sh"):  # check_bypasses does not read shell
        return 0
    pattern = bypasses._PYTHON if path.endswith(".py") else bypasses._SCRIPT
    return sum(len(pattern.findall(where)) for _, where, _ in bypasses._rows(path, text) or ())


def _reason_lines(text: bytes) -> int:
    return sum(any(reason.search(line) for reason in _REASONS)
               for line in text.decode("utf-8", "replace").split("\n"))


def _copied(inside: dict[str, bytes], scopes: list[str]) -> Count | str:
    """The finder reads files on disk, so the counted ones are written to a folder of their own."""
    cleat = copies.load_cleat()
    with tempfile.TemporaryDirectory(prefix="code-numbers-") as folder:
        for path, text in inside.items():
            target = Path(folder, path)
            target.parent.mkdir(parents=True, exist_ok=True)
            target.write_bytes(text)
        sources = copies.source_files(cleat, Path(folder), scopes)
        if not sources:
            return f"no file in {', '.join(scopes)} is one the copy finder reads"
        found = cleat.duplication.find(sources.values(), folder, copies.MIN_LINES)
    return Count(len(found), Counter(path for clone in found for path in {place[0] for place in clone.locations}))


def _on_a_cycle(inside: dict[str, bytes], scopes: list[str], package_root: str) -> Count | str:
    tree = {path: imports.read_module(text) for path, text in inside.items() if path.endswith(".py")}
    if not tree:
        return f"no Python file in {', '.join(scopes)}"
    edges = imports.graph(tree, package_root)
    return _per_file(Counter(source for (source, _), _ in imports.cycles(edges, list(edges))))


def _scoped(texts: dict[str, bytes], scopes: list[str] | None, package_root: str) -> Counts:
    """The two numbers that are read in the repo's code folders only."""
    pair = ("copied_blocks", "imports_on_a_cycle")
    if not scopes:
        return dict.fromkeys(pair, "no code folder is known for this repo: name one with --scope")
    folders = [PurePosixPath(scope).as_posix() for scope in scopes]
    held = {folder: [path for path in texts if folder == "." or path.startswith(f"{folder}/")] for folder in folders}
    if empty := [folder for folder, paths in held.items() if not paths]:
        return dict.fromkeys(pair, f"no counted source file in {', '.join(empty)}")
    inside = {path: texts[path] for paths in held.values() for path in paths}
    return {pair[0]: _copied(inside, folders), pair[1]: _on_a_cycle(inside, folders, package_root)}


def count_at(root: Path, commit: str, scopes: list[str] | None, package_root: str) -> Counts:
    """Each number at `commit`, or why it could not be counted there."""
    try:
        texts = texts_at(root, copies.commit_id(root, commit))
    except size.NoBase as exc:
        return dict.fromkeys(NUMBERS, str(exc))
    if not texts:
        return dict.fromkeys(NUMBERS, f"{commit[:12]} holds no counted source file")
    trees = {path: size.parsed(text) for path, text in texts.items() if path.endswith(".py")}
    lines = {path: text.count(b"\n") for path, text in texts.items()}
    found: Counts = {
        "biggest_file": Count(max(lines.values()), lines),
        "files_over": _per_file({path: 1 for path, count in lines.items() if count > size.SIZE_THRESHOLD}),
        "functions_over": _per_file({path: sum(one.length > size.FUNCTION_THRESHOLD
                                               for one in size.functions(tree).values())
                                     for path, tree in trees.items() if tree}),
        **_scoped(texts, scopes, package_root),
        "reasons": _per_file({path: _reason_lines(text) for path, text in texts.items()}),
        "bypasses": _per_file({path: _marks(path, text) for path, text in texts.items()})}
    if broken := sorted(path for path, tree in trees.items() if tree is None):
        found.update(dict.fromkeys(NEED_PYTHON, f"{', '.join(broken)} does not parse at {commit[:12]}"))
    return found


def _grew_most(now: dict[str, int], then: dict[str, int]) -> list[str]:
    grew = {path: count - then.get(path, 0) for path, count in now.items()}
    return sorted((path for path in grew if grew[path] > 0), key=lambda path: (-grew[path], path))[:NAMED]


def measurements(now: Counts, then: Counts | None) -> dict[str, dict]:
    """`count` for each number, `change` when there is an earlier commit, and the files behind it."""
    found = {}
    for name in NUMBERS:
        one, old = now[name], then[name] if then else None
        result: dict = {"count": measure.unavailable(one) if isinstance(one, str) else one.total}
        if name == "biggest_file" and isinstance(one, Count):
            result["files"] = [min(one.files, key=lambda path: (-one.files[path], path))]
        if then and (reason := next((side for side in (one, old) if isinstance(side, str)), None)):
            result["change"] = measure.unavailable(reason)
        elif then:
            result["change"] = one.total - old.total
            if result["change"] > 0 and "files" not in result:
                result["files"] = _grew_most(one.files, old.files)
        found[name] = result
    return found


def places(repo: str, scopes: list[str] | None = None, package_root: str | None = None) -> tuple[list[str] | None, str]:
    known, start = SCOPES.get(repo.rpartition("/")[2].lower(), (None, "."))
    return scopes or known, package_root or start


def _change_and_rises(result: dict, earlier: dict | None, not_newer: bool) -> dict:
    """One number's row: the change since the last review, and how often it rose in a row."""
    if earlier is None:
        return {**result, "change": measure.unavailable(FIRST_REVIEW), "rises_in_a_row": 0}
    rises = earlier["measurements"].get("rises_in_a_row", 0)
    if not_newer:
        return {**result, "change": measure.unavailable(NOT_NEWER), "rises_in_a_row": rises}
    if isinstance(result["change"], int):
        rises = rises + 1 if result["change"] > 0 else 0
    return {**result, "rises_in_a_row": rises}


def rows(repo: str, root: Path, commit: str, earlier_sha: str | None, earlier: dict[str, dict]) -> list[dict]:
    """The ledger's `code` rows. `earlier` is the last machine ledger's rows by id, and
    `earlier_sha` the commit it measured."""
    ids = {name: f"{repo}:{name}" for name in NUMBERS}
    before = {name: earlier.get(f"code:{one}") for name, one in ids.items()}
    not_newer = bool(earlier_sha) and size.git(root, "merge-base", "--is-ancestor", commit, earlier_sha).returncode == 0
    compare = earlier_sha and not not_newer and any(before.values())
    where = places(repo)
    found = measurements(count_at(root, commit, *where), count_at(root, earlier_sha, *where) if compare else None)
    return [measure.row("code", ids[name], repo, _change_and_rises(found[name], before[name], not_newer))
            for name in NUMBERS]


def _line(name: str, result: dict) -> str:
    count, change = result["count"], result.get("change")
    text = f"{name}: " + (f"unavailable: {count['unavailable']}" if isinstance(count, dict) else str(count))
    if isinstance(change, dict):
        text += f" (change unavailable: {change['unavailable']})"
    elif change is not None:
        text += f" ({change:+d})"
    return " ".join([text, *result.get("files", [])])


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("--root", type=Path, required=True, help="a checkout of the repo to count")
    parser.add_argument("--at", default="HEAD", help="the commit to count (default: HEAD)")
    parser.add_argument("--since", help="an earlier commit, to print each change")
    parser.add_argument("--scope", action="append", help="a folder read for copies and imports (repeatable)")
    parser.add_argument("--package-root", help="the folder that dotted module names start from")
    args = parser.parse_args(argv)
    try:
        commit = copies.commit_id(args.root, args.at)
    except size.NoBase as exc:
        print(f"code-numbers: {args.root}: {exc}", file=sys.stderr)
        return 2
    where = places(check_log.repo_name(args.root), args.scope, args.package_root)
    then = count_at(args.root, args.since, *where) if args.since else None
    for name, result in measurements(count_at(args.root, commit, *where), then).items():
        print(_line(name, result))
    return 0


if __name__ == "__main__":
    sys.exit(main())
