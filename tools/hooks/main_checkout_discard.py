#!/usr/bin/env python3
"""Deny git commands that discard uncommitted changes in a main checkout.

harmonic-forge#303. A main checkout is shared by the operator and every lane,
and uncommitted work is in no reflog. Called once per command segment by
`block_lane1_status_claims.decision()`, which tracks the directory.

The check reads git's command line, a grammar this repo does not own, so it
recognizes `checkout`, `restore`, `reset` and `stash` only and allows what it
cannot read: it stops an accident, not a bypass. It never reads `LANE`.
"""
from __future__ import annotations

import os
import re
import subprocess
import sys
from pathlib import Path

from shell_parse import strip_invocation_prefix

#: A whole redirect operator, whose target is the next token.
_REDIRECT = re.compile(r"^(?:\d*|&)(?:>>?|<{1,3})\|?$")
#: A redirect glued to its target, or to the word before it.
_GLUED = re.compile(r"^(?P<word>[^<>]*?)(?:[<>].*)$")

#: git's own options that take a separate value.
_GIT_VALUE_FLAGS = {"-C", "-c", "--git-dir", "--work-tree", "--namespace",
                    "--exec-path", "--super-prefix", "--config-env", "--attr-source"}
_STASH_DISCARDS = {"push", "save", "drop", "clear"}
_RESTORE_VALUE_FLAGS = {"--source", "--pathspec-from-file"}


def _without_redirections(tokens: list[str]) -> list[str]:
    kept: list[str] = []
    skip = False
    for token in tokens:
        if skip:
            skip = False
            continue
        if _REDIRECT.match(token):
            skip = True
            continue
        glued = _GLUED.match(token)
        if glued:
            word = glued.group("word")
            if word and not word.isdigit() and word != "&":
                kept.append(word)
            skip = token.endswith((">", "<"))
            continue
        kept.append(token)
    return kept


def _restore_writes_worktree(args: list[str]) -> bool:
    staged = worktree = False
    index = 0
    while index < len(args) and args[index] != "--":
        token = args[index]
        index += 1
        if token.startswith("--"):
            if len(token) >= 4 and "--staged".startswith(token):
                staged = True
            elif len(token) >= 3 and "--worktree".startswith(token):
                worktree = True
            elif token in _RESTORE_VALUE_FLAGS:
                index += 1
        elif token.startswith("-"):
            for position, letter in enumerate(token[1:], start=1):
                if letter == "s":  # --source: the rest, or the next token
                    if position == len(token) - 1:
                        index += 1
                    break
                staged = staged or letter == "S"
                worktree = worktree or letter == "W"
    return worktree or not staged


def _discards(subcommand: str, args: list[str]) -> bool:
    before = args[:args.index("--")] if "--" in args else args
    if "--help" in before or "-h" in before:
        return False
    if subcommand == "checkout":
        return ("--" in args and args.index("--") < len(args) - 1) or "." in args
    if subcommand == "restore":
        return _restore_writes_worktree(args)
    if subcommand == "reset":
        return "--hard" in before
    if subcommand == "stash":
        return not args or args[0].startswith("-") or args[0] in _STASH_DISCARDS
    return False


def discarding_form(segment: list[str]) -> tuple[str, list[str]] | None:
    """`(command form, -C values)` when `segment` is a discarding git command."""
    tokens = _without_redirections(strip_invocation_prefix(segment))
    if not tokens or Path(tokens[0]).name != "git":
        return None
    directories: list[str] = []
    index = 1
    while index < len(tokens) and tokens[index].startswith("-"):
        flag = tokens[index]
        if flag.split("=", 1)[0] in ("--git-dir", "--work-tree"):
            return None
        if flag == "-C" and index + 1 < len(tokens):
            directories.append(tokens[index + 1])
        index += 2 if flag in _GIT_VALUE_FLAGS else 1
    if index >= len(tokens) or not _discards(tokens[index], tokens[index + 1:]):
        return None
    return " ".join(["git", *tokens[index:]]), directories


def _acted_on(cwd: Path, directories: list[str]) -> Path | None:
    for value in directories:
        if "$" in value or "`" in value:
            return None
        try:
            path = Path(value).expanduser()
        except RuntimeError:
            return None
        cwd = path if path.is_absolute() else cwd / path
    return cwd


def _main_checkout(directory: Path) -> Path | None:
    """The onboarded main checkout `directory` is in, or None. A linked
    worktree reports its own root, so it never matches."""
    env = {key: value for key, value in os.environ.items() if not key.startswith("GIT_")}
    try:
        found = subprocess.run(
            ["git", "-C", str(directory), "rev-parse", "--show-toplevel"],
            capture_output=True, text=True, timeout=5, env=env)
        if found.returncode != 0 or not found.stdout.strip():
            return None
        root = Path(found.stdout.strip()).resolve()
        sys.path.insert(0, str(Path(__file__).resolve().parent.parent / "onboard"))
        import manifest  # noqa: PLC0415 -- only once a discarding form is seen
        listed = {path.resolve() for path in manifest.lane_repo_checkouts()}
    except Exception:  # noqa: BLE001 -- an unreadable checkout or manifest allows
        return None
    return root if root in listed else None


def discard_refusal(segment: list[str], cwd: Path | None) -> str | None:
    """The refusal for one segment, else None. `cwd` is None when the command
    changed to a directory that cannot be resolved."""
    form = discarding_form(segment)
    if form is None or cwd is None:
        return None
    directory = _acted_on(cwd, form[1])
    root = _main_checkout(directory) if directory is not None else None
    if root is None:
        return None
    return (f"Blocked: `{form[0]}` discards uncommitted changes in the main "
            f"checkout {root}, which other sessions share, and they cannot be "
            "recovered (harmonic-forge#303). Do the work in a worktree "
            "(`git worktree add`).")
