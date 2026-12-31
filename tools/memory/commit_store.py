#!/usr/bin/env python3
"""Commit the memory store's changes, once per run (harmonic-forge#1786).

    commit_store.py [--store PATH] [--dry-run]

Sessions write files in the store and never commit them. `forge-memory-commit.timer` runs this
every hour. It commits only in the store's own git repository, and never pushes.

A file whose staged text has the shape of a key is left out and named, without its text, and the
run exits 1; the rest is still committed. Only `secret_scan`'s fixed shapes count here. Its
keyword, address and long-string kinds were written for a one-line probe, and they match hundreds
of ordinary notes. A folder that is a git repository of its own is left out and named in the
same way, because git would record only a pointer to it.

What is scanned is what is committed, by object id, while sessions write files. The limit: another
git process that stages a file between the scan and the commit gets it committed unscanned.

Exit 0: committed, or nothing to commit. 1: a file was left out. 2: git refused, or the store is
not a repository this may commit in. A lock that another git process holds is a refusal; it is
never removed.
"""
from __future__ import annotations

import argparse
import os
import subprocess
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))

import secret_scan  # noqa: E402  the path is set on the line above
from store_path import resolve_store  # noqa: E402  the path is set on the line above

SHAPES = frozenset(kind for kind, _pattern in secret_scan._SHAPES)
#: Two of git's file modes, and what is said of a folder with the second.
DELETED, REPOSITORY, NESTED = "000000", "160000", "a git repository of its own"
#: Files git keeps while an operation is half done.
UNDER_WAY = ("MERGE_HEAD", "CHERRY_PICK_HEAD", "REVERT_HEAD", "rebase-merge", "rebase-apply")


class Refused(Exception):
    """Why this run may not commit."""


def git(store: Path, *args: str) -> bytes:
    # An inherited GIT_DIR, which a git hook exports, would win over `-C`.
    env = {name: value for name, value in os.environ.items() if not name.startswith("GIT_")}
    done = subprocess.run(["git", "-C", str(store), *args], capture_output=True, timeout=120, env=env)
    if done.returncode:
        raise Refused(f"git {args[0]}: {(done.stderr or done.stdout).decode('utf-8', 'replace').strip()}")
    return done.stdout


def check_repository(store: Path) -> None:
    top = git(store, "rev-parse", "--show-toplevel").decode().rstrip("\n")
    if Path(top) != store.resolve():
        raise Refused(f"{store} is inside the repository {top}, not one of its own")
    git(store, "symbolic-ref", "-q", "HEAD")  # a detached HEAD fails here
    git(store, "rev-parse", "--verify", "-q", "HEAD")  # and a repository with no commit here
    folder = Path(git(store, "rev-parse", "--absolute-git-dir").decode().rstrip("\n"))
    if found := [name for name in UNDER_WAY if (folder / name).exists()]:
        raise Refused(f"a git operation is under way ({found[0]})")
    if git(store, "ls-files", "--unmerged"):  # a conflict from `git stash pop` leaves none of those files
        raise Refused("a file has an unresolved conflict")


def key_shapes(content: bytes) -> list[str]:
    return [kind for kind in secret_scan.findings(content.decode("utf-8", "replace")) if kind in SHAPES]


def staged(store: Path) -> list[tuple[str, str, str]]:
    """The mode, object id and path of each staged change."""
    out = git(store, "diff", "--cached", "--raw", "--no-abbrev", "--no-renames", "--ignore-submodules=none", "-z")
    fields = out.decode("utf-8", "surrogateescape").split("\0")
    return [(row.split()[1], row.split()[3], path) for row, path in zip(fields[::2], fields[1::2])]


def changed(store: Path) -> list[str]:
    """What a run would stage. `-uall`, because a new folder is otherwise one row."""
    out = git(store, "status", "--porcelain", "--no-renames", "-uall", "-z")
    return [row[3:].decode("utf-8", "surrogateescape") for row in out.split(b"\0") if row]


def run(store: Path, dry_run: bool = False) -> int:
    check_repository(store)
    if dry_run:
        paths = changed(store)
        flagged = {path: kinds for path in paths if (store / path).is_file()
                   and (kinds := key_shapes((store / path).read_bytes()))}
        flagged |= {path: [NESTED] for path in paths if path.endswith("/")}
        count = len(paths) - len(flagged)
    else:
        git(store, "add", "-A")
        flagged = {path: kinds for mode, oid, path in staged(store) if mode != DELETED
                   and (kinds := [NESTED] if mode == REPOSITORY else key_shapes(git(store, "cat-file", "blob", oid)))}
        for path in flagged:
            git(store, "restore", "--staged", "--", f":(literal){path}")
        count = len(staged(store))
    if count and not dry_run:
        git(store, "commit", "-q", "-m", f"Store snapshot: {count} files")
    print(f"memory-commit: {'would commit' if dry_run else 'committed'} {count} files"
          if count else "memory-commit: nothing to commit")
    for path, kinds in flagged.items():
        print(f"memory-commit: LEFT OUT {path!r}: {', '.join(kinds)}", file=sys.stderr)
    return 1 if flagged else 0


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Commit the memory store's changes.")
    parser.add_argument("--store", type=Path, help="this store instead of the configured one")
    parser.add_argument("--dry-run", action="store_true", help="say what a run would do, and stage nothing")
    args = parser.parse_args(argv)
    try:
        return run(args.store or resolve_store(), args.dry_run)
    except (Refused, OSError, subprocess.TimeoutExpired) as error:
        print(f"memory-commit: REFUSED: {error}", file=sys.stderr)
        return 2


if __name__ == "__main__":
    sys.exit(main())
