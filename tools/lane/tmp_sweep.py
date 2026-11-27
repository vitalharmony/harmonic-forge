#!/usr/bin/env python3
"""Remove the user's stale temp trees and log the top inode consumers (harmonic-forge#1600, #1653).

Two roots: the real temp dir and `~/.cache/claude-tmp` (the launcher sibling's
`CLAUDE_CODE_TMPDIR`), de-duplicated by realpath. Four rules, each a directory per
`os.lstat` (never a symlink), owned by the current user, holding nothing on another
device and no entry modified within the rule's threshold:

1. `mkdtemp`: a top-level `tmp` + 8 of `[a-z0-9_]`, 2 h.
2. `hf-test-run`: a top-level `hf-test-run-*` (tools/run_tests.py's run root), 2 h.
3. `claude-session`: `claude-<uid>/<project>/<session>` under either root, where the
   project name starts with `-` and the session name is a UUID, 24 h. Nothing else
   under `claude-<uid>` (`bundled-skills`, `bash-edit-diff`, `mypy-cache`) is a candidate.
   Known residual: a session idle over 24 h loses its scratchpad and task output.
4. `regenerable-cache`: a top-level `pytest-of-<user>` or `node-compile-cache`, 2 h.

Each run that is not `--dry-run` appends one JSON line under a lock to `REAP_LOG`,
kept to its last `LOG_MAX_LINES`, naming the top 10 inode consumers. Stdlib only,
never probing temp space: it must run with /tmp full. Prints `tmp-sweep: removed N`
only when N > 0; `--dry-run` lists each match with its rule and removes nothing."""
from __future__ import annotations

import argparse
import fcntl
import heapq
import json
import os
import pwd
import re
import shutil
import stat
import sys
import tempfile
import time
from datetime import datetime, timezone
from pathlib import Path
from typing import Callable, NamedTuple

NAME = re.compile(r"tmp[a-z0-9_]{8}")
HF_TEST_RUN_PREFIX = "hf-test-run-"
SESSION = re.compile(r"[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}")
STALE_SECONDS = 2 * 60 * 60
#: The operator's tmp-clean.sh rule; the known residual above is this constant.
SESSION_STALE_SECONDS = 24 * 60 * 60
#: harmonic-forge#1114: a contained run records the real temp dir here.
REAL_TMPDIR_ENV = "HF_REAL_TMPDIR"
#: harmonic-forge#1653: overrides, so a test run never sweeps or logs the real paths.
REAP_LOG_ENV = "HF_TMP_REAP_LOG"
CLAUDE_TMP_ENV = "HF_CLAUDE_TMP_ROOT"
#: forge-tmp-reap.service sets this to `timer`. Not INVOCATION_ID: every process
#: of a systemd user session (a lane's tmux included) inherits that one.
SOURCE_ENV = "HF_TMP_REAP_SOURCE"
#: The run log, read by harmonic-forge#1656. Spelled once; `reap_log()` applies the override.
REAP_LOG = Path.home() / ".claude" / "state" / "tmp-reap" / "tmp-reap.jsonl"
LOG_MAX_LINES = 500
TOP_N = 10


class Match(NamedTuple):
    rule: str
    path: Path


def sweep_root() -> Path:
    """HF_REAL_TMPDIR, else TMPDIR, else /tmp: never gettempdir(), whose probe moves off a full dir."""
    return Path(os.environ.get(REAL_TMPDIR_ENV) or os.environ.get("TMPDIR") or "/tmp")


def claude_tmp_root() -> Path:
    return Path(os.environ.get(CLAUDE_TMP_ENV) or Path.home() / ".cache" / "claude-tmp")


def reap_log() -> Path:
    return Path(os.environ.get(REAP_LOG_ENV) or REAP_LOG)


def sweep_roots() -> list[Path]:
    """The temp root, then the Claude temp root when it exists and is not the same dir."""
    roots = [sweep_root()]
    extra = claude_tmp_root()
    if os.path.isdir(extra) and os.path.realpath(extra) != os.path.realpath(roots[0]):
        roots.append(extra)
    return roots


def _lstat(path: Path | str) -> os.stat_result:
    """The one stat every check uses: never follows a symlink."""
    return os.lstat(path)


def _owned_dir(path: Path, uid: int) -> os.stat_result | None:
    try:
        info = _lstat(path)
    except OSError:
        return None  # Gone since the listing.
    return info if stat.S_ISDIR(info.st_mode) and info.st_uid == uid else None


def _listdir(path: Path) -> list[str]:
    try:
        return sorted(os.listdir(path))
    except OSError:
        return []


def is_stale(path: Path, info: os.stat_result, cutoff: float) -> bool:
    """True when nothing in the tree, the dir itself included, was modified after
    `cutoff`, and nothing in it is on another device. Never follows a symlink; stops
    at the first newer entry. An unreadable subdir is judged by its own mtime: only
    its owner could have written under it."""
    if info.st_mtime > cutoff:
        return False
    stack = [str(path)]
    while stack:
        directory = stack.pop()
        try:
            names = os.listdir(directory)
        except OSError:
            continue
        for name in names:
            child = os.path.join(directory, name)
            try:
                child_info = _lstat(child)
            except OSError:
                continue  # Gone since the listing.
            if child_info.st_dev != info.st_dev:
                return False  # Never leave the candidate's filesystem, nor remove into another.
            if child_info.st_mtime > cutoff:
                return False
            if stat.S_ISDIR(child_info.st_mode):
                stack.append(child)
    return True


def count_entries(path: Path) -> int:
    """Inodes in the tree (the root included) by the same walk: no symlink, one device."""
    try:
        info = _lstat(path)
    except OSError:
        return 0
    total = 1
    if not stat.S_ISDIR(info.st_mode):
        return total
    stack = [str(path)]
    while stack:
        directory = stack.pop()
        try:
            names = os.listdir(directory)
        except OSError:
            continue
        for name in names:
            child = os.path.join(directory, name)
            try:
                child_info = _lstat(child)
            except OSError:
                continue
            total += 1
            if stat.S_ISDIR(child_info.st_mode) and child_info.st_dev == info.st_dev:
                stack.append(child)
    return total


def _user_name(uid: int) -> str:
    try:
        return pwd.getpwuid(uid).pw_name
    except KeyError:
        return os.environ.get("USER", "")


def top_level_rule(name: str, user: str) -> tuple[str, int] | None:
    """Rules 1, 2 and 4: a top-level name's rule and threshold, or None."""
    if NAME.fullmatch(name):
        return "mkdtemp", STALE_SECONDS
    if name.startswith(HF_TEST_RUN_PREFIX):
        return "hf-test-run", STALE_SECONDS
    if name == "node-compile-cache" or (user and name == f"pytest-of-{user}"):
        return "regenerable-cache", STALE_SECONDS
    return None


def session_dirs(root: Path, uid: int) -> list[Path]:
    """Rule 3's shape: `claude-<uid>/<-project>/<uuid>`, each level a real dir, never a symlink."""
    found: list[Path] = []
    base = root / f"claude-{uid}"
    if _owned_dir(base, uid) is None:
        return found
    for project in _listdir(base):
        if not project.startswith("-"):
            continue
        project_dir = base / project
        if _owned_dir(project_dir, uid) is None:
            continue
        found.extend(project_dir / session for session in _listdir(project_dir)
                     if SESSION.fullmatch(session))
    return found


def stale_matches(roots: list[Path], now: float, uid: int) -> list[Match]:
    """Every tree this sweep may remove. Rules 1, 2 and 4 apply under `roots[0]`
    only; rule 3 under every root."""
    matches: list[Match] = []
    if not roots:
        return matches
    user = _user_name(uid)
    for name in _listdir(roots[0]):
        rule = top_level_rule(name, user)
        if rule is None:
            continue
        path = roots[0] / name
        info = _owned_dir(path, uid)
        if info is not None and is_stale(path, info, now - rule[1]):
            matches.append(Match(rule[0], path))
    for root in roots:
        for path in session_dirs(root, uid):
            info = _owned_dir(path, uid)
            if info is not None and is_stale(path, info, now - SESSION_STALE_SECONDS):
                matches.append(Match("claude-session", path))
    return matches


def remove_tree(directory: Path) -> str | None:
    """Private copy of tools/gh/kill_check.py's remove_tree: repair permissions, then remove."""
    if not directory.exists():
        return None
    try:
        directory.chmod(stat.S_IRWXU)
        for root, dirs, _files in os.walk(directory, topdown=True, followlinks=False):
            for name in dirs:
                child = Path(root) / name
                if not child.is_symlink():
                    child.chmod(stat.S_IRWXU)
        shutil.rmtree(directory)
    except OSError as exc:
        return str(exc)
    return None if not directory.exists() else f"{directory} still exists"


def sweep(roots: list[Path], now: float, uid: int, dry_run: bool) -> list[Match]:
    """With `dry_run`, the stale owned matches; else the ones actually removed."""
    matches = stale_matches(roots, now, uid)
    if dry_run:
        return matches
    for match in matches:
        remove_tree(match.path)
    return [match for match in matches if not os.path.lexists(match.path)]


def _pct(total: int, free: int, avail: int) -> float | None:
    """df's use percentage; None when the filesystem reports no total (btrfs inodes)."""
    used = total - free
    denominator = used + avail
    return round(100 * used / denominator, 1) if total and denominator else None


def root_usage(root: Path) -> dict:
    try:
        vfs = os.statvfs(root)
    except OSError:
        return {"path": str(root), "inode_pct": None, "space_pct": None}
    return {"path": str(root),
            "inode_pct": _pct(vfs.f_files, vfs.f_ffree, vfs.f_favail),
            "space_pct": _pct(vfs.f_blocks, vfs.f_bfree, vfs.f_bavail)}


def top_consumers(roots: list[Path], uid: int, count: Callable[[Path], int] = count_entries) -> list[list]:
    """The `TOP_N` largest by inode count, descending: each root's top-level entries
    and each rule-3-shaped session dir."""
    candidates: list[Path] = []
    for root in roots:
        candidates.extend(root / name for name in _listdir(root))
        candidates.extend(session_dirs(root, uid))
    counted = ((str(path), count(path)) for path in candidates)
    return [[path, inodes] for path, inodes in heapq.nlargest(TOP_N, counted, key=lambda item: item[1])]


def log_record(roots: list[Path], removed: int, uid: int) -> dict:
    return {"ts": datetime.now(timezone.utc).isoformat(),
            "source": "timer" if os.environ.get(SOURCE_ENV) == "timer" else "tick",
            "roots": [root_usage(root) for root in roots],
            "removed": removed,
            "top": top_consumers(roots, uid)}


def append_log(record: dict, log: Path) -> None:
    """Append one line under an exclusive lock, then keep only the last `LOG_MAX_LINES`."""
    log.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
    with open(log.parent / f"{log.name}.lock", "a", encoding="utf-8") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX)
        try:
            with open(log, "a", encoding="utf-8") as handle:
                handle.write(json.dumps(record, sort_keys=True) + "\n")
            lines = log.read_text(encoding="utf-8").splitlines(keepends=True)
            if len(lines) > LOG_MAX_LINES:
                # dir= is explicit, so mkstemp never probes the default temp dir.
                fd, tmp = tempfile.mkstemp(dir=log.parent, prefix=f".{log.name}.")
                try:
                    with os.fdopen(fd, "w", encoding="utf-8") as handle:
                        handle.writelines(lines[-LOG_MAX_LINES:])
                    os.replace(tmp, log)
                except BaseException:
                    if os.path.lexists(tmp):
                        os.unlink(tmp)
                    raise
        finally:
            fcntl.flock(lock, fcntl.LOCK_UN)


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        description="Remove the current user's stale temp trees; log the top inode consumers.")
    parser.add_argument("--dry-run", action="store_true",
                        help="list each match with its rule; remove and log nothing")
    args = parser.parse_args(argv)
    roots = sweep_roots()
    uid = os.getuid()
    matches = sweep(roots, time.time(), uid, args.dry_run)
    if args.dry_run:
        for match in matches:
            print(f"{match.rule}: {match.path}")
        where = ", ".join(str(root) for root in roots)
        print(f"tmp-sweep --dry-run: {len(matches)} stale owned match(es) under {where}")
        return 0
    if matches:
        print(f"tmp-sweep: removed {len(matches)}")
    try:
        append_log(log_record(roots, len(matches), uid), reap_log())
    except Exception as exc:  # noqa: BLE001 - a log error never fails the sweep.
        print(f"tmp-sweep: log not written: {exc}", file=sys.stderr)
    return 0


if __name__ == "__main__":
    sys.exit(main())
