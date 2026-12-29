#!/usr/bin/env python3
"""Check every commit marked move-only that is not yet on main (harmonic-forge#2286).

    python3 tools/refactor/move_only.py [--repo DIR]

A commit is marked by a line that is exactly `Move-only: yes`, anywhere in its
message. Each marked commit in `merge-base(origin/main, HEAD)..HEAD` is compared
with its parent by `check_move.py`, with the stricter rules that `move_rules.py`
keeps for marked commits. An unmarked commit is not judged.

A line that starts with `move-only:` in any case and is not exactly the mark stops
the run, so a misspelled mark never passes as no mark.

`mise run precheck` and `mise run local-check` both run this file.

Exit codes: 0 every marked commit is a pure move, or none is marked; 1 one is
not; 2 nothing can be said (a misspelled mark, no `origin/main`, a shallow clone,
or a file that does not parse).
"""
from __future__ import annotations

import argparse
import sys

import check_move

MARK = "Move-only: yes"


class CannotTell(Exception):
    """Why no answer can be given."""


def is_marked(sha: str, message: str) -> bool:
    lines = message.split("\n")
    for line in lines:
        if line != MARK and line.lower().startswith("move-only:"):
            raise CannotTell(f"commit {sha[:12]} has the line {line!r}; write exactly `{MARK}`, or reword it")
    return MARK in lines


def marked_commits(repo: str) -> list[tuple[str, list[str]]]:
    """(commit, its parents) for each marked commit that is not on `origin/main`, oldest first."""
    if check_move._git(repo, "rev-parse", "--is-shallow-repository").strip() != "false":
        raise CannotTell("this is a shallow clone; run `git fetch --unshallow`, or set `fetch-depth: 0` in CI")
    try:
        base = check_move._git(repo, "merge-base", "refs/remotes/origin/main", "HEAD").strip()
    except RuntimeError as why:
        raise CannotTell(f"no common commit with origin/main; run `git fetch origin main` ({why})") from why
    log = check_move._git(repo, "log", "--reverse", "--format=%H%x00%P%x00%B%x01", f"{base}..HEAD")
    rows = [row.lstrip("\n").split("\0") for row in log.split("\x01") if row.strip()]
    return [(sha, parents.split()) for sha, parents, message in rows if is_marked(sha, message)]


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=(__doc__ or "").split("\n")[0])
    parser.add_argument("--repo", default=".", help="repository directory")
    repo = parser.parse_args(argv).repo
    bad = 0
    try:
        commits = marked_commits(repo)
        for sha, parents in commits:
            if len(parents) != 1:
                print(f"move-only: commit {sha[:12]} is marked, and has {len(parents)} parents; "
                      "a marked commit has one", file=sys.stderr)
                bad += 1
                continue
            report = check_move.run_check(repo, parents[0], sha, {}, marked=True)
            if check_move.has_failures(report):
                print(f"move-only: commit {sha[:12]} is marked `{MARK}` and is not a pure move:\n"
                      f"{check_move.render_text(report)}\n", file=sys.stderr)
                bad += 1
            else:
                notes = "".join(f"\n  {line}" for line in report.rules.lines())
                print(f"move-only: commit {sha[:12]} is a pure move{notes}")
    except (CannotTell, RuntimeError, OSError, ValueError) as why:
        print(f"move-only: cannot tell: {why}", file=sys.stderr)
        return 2
    if bad:
        print("move-only: put the other changes in an unmarked commit. If a commit named here is already on "
              "main, this clone is behind: run `git fetch origin main`.", file=sys.stderr)
        return 1
    if not commits:
        print("move-only: no marked commit to check")
    return 0


if __name__ == "__main__":
    sys.exit(main())
