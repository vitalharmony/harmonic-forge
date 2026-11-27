#!/usr/bin/env python3
"""Remove the user's stale temp trees and log the top inode consumers (harmonic-forge#1600, #1653).

Two roots: the real temp dir and `~/.cache/claude-tmp` (the launcher sibling's
`CLAUDE_CODE_TMPDIR`), de-duplicated by realpath. Four rules, each a directory per
`os.lstat` (never a symlink), owned by the current user, and removed only when
`provably_removable` positively proves it stale and unused (harmonic-forge#1653
pass-1 PATCH). That one predicate is False on every error, unknown or missing
signal. It runs in the scan and again under the candidate's own flock right
before removal: everything on the root's device, no mount point at or under it,
nothing in it held by a process of the user (cwd, root, exe, fd or mapping, by
identity), every entry listable and stat-able, and no entry's max(mtime, ctime)
within the rule's threshold. A run holds a flock on every root's dir fd; a
locked candidate is in use (the tmpfiles.d convention). Residuals: another
user's or a non-dumpable process is outside the /proc veto; removal is path-based
after the locked recheck (good faith); a holder of a root's flock delays the
sweep for as long as it holds it.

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
import errno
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
#: Read at call time, so a test can point it at a dir that does not exist.
PROC = Path("/proc")


class Match(NamedTuple):
    rule: str
    path: Path


def _clock() -> float:
    """The sweep's `now`; tests patch it, because ctime cannot be set backward."""
    return time.time()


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


def _fstat(fd: int) -> os.stat_result:
    """The candidate's own stat, through the fd its lock is held on."""
    return os.fstat(fd)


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


def _fresh_after(info: os.stat_result, cutoff: float) -> bool:
    """ctime counts: `cp -a`, `rsync -a`, `copytree` and `tar x` can set mtime back, never ctime."""
    return max(info.st_mtime, info.st_ctime) > cutoff


class Live(NamedTuple):
    """One read of what is in use. `ids`: the (st_dev, st_ino) of every cwd,
    root, exe and open fd of the uid's other processes. `inodes`: every inode
    those processes have mapped (/proc/<pid>/maps, matched on inode alone).
    `mounts`: every mount point. Identity, not path strings, so another mount
    namespace's spelling or a ` (deleted)` suffix cannot hide a holder."""
    ids: frozenset[tuple[int, int]]
    inodes: frozenset[int]
    mounts: frozenset[str]


_OCTAL = re.compile(r"\\([0-7]{3})")
#: A process that exited, or is non-dumpable, is skipped; any other error is unknown.
_SKIP_ERRNOS = (errno.ENOENT, errno.ESRCH, errno.EACCES)


def read_mounts() -> frozenset[str] | None:
    """Every mount point in /proc/self/mountinfo, octal escapes decoded; None when
    it cannot be read or parsed."""
    try:
        text = (PROC / "self" / "mountinfo").read_text(encoding="utf-8", errors="surrogateescape")
    except OSError:
        return None
    mounts = set()
    for line in text.splitlines():
        fields = line.split(" ")
        if len(fields) < 5 or not fields[4].startswith("/"):
            return None  # Unparseable: unknown, so keep.
        mounts.add(_OCTAL.sub(lambda m: chr(int(m.group(1), 8)), fields[4]))
    return frozenset(mounts)


class _Unknown(Exception):
    """A process the uid owns could not be read for a reason other than exiting."""


def _skip(exc: OSError) -> None:
    if exc.errno not in _SKIP_ERRNOS:
        raise _Unknown from exc


def _identity(path: Path, ids: set[tuple[int, int]]) -> None:
    try:
        info = os.stat(path)  # Follows the /proc magic link to the object itself.
    except OSError as exc:
        _skip(exc)
        return
    ids.add((info.st_dev, info.st_ino))


def _process(base: Path, own: bool, ids: set[tuple[int, int]], inodes: set[int]) -> None:
    """One process's cwd always; its root, exe, fds and maps unless it is this sweep."""
    _identity(base / "cwd", ids)
    if own:
        return
    _identity(base / "root", ids)
    _identity(base / "exe", ids)
    try:
        names = os.listdir(base / "fd")
    except OSError as exc:
        _skip(exc)
        names = []
    for name in names:
        _identity(base / "fd" / name, ids)
    try:
        maps = (base / "maps").read_text(encoding="utf-8", errors="surrogateescape")
    except OSError as exc:
        _skip(exc)
        maps = ""
    for line in maps.splitlines():
        fields = line.split()
        if len(fields) < 5 or not fields[4].isdigit():
            raise _Unknown(line)
        if fields[4] != "0":
            inodes.add(int(fields[4]))


def live_state(uid: int) -> Live | None:
    """What the uid's processes hold, and the mount points. None, so the run
    removes nothing, when /proc, /proc/self/fd or mountinfo cannot be read, or
    when a process the uid owns fails with anything but ENOENT, ESRCH or EACCES.
    The sweep's own process contributes its cwd only: its own candidate and
    lock fds would otherwise veto themselves."""
    mounts = read_mounts()
    if mounts is None:
        return None
    try:
        pids = [name for name in os.listdir(PROC) if name.isdigit()]
        os.listdir(PROC / "self" / "fd")
    except OSError:
        return None
    me = str(os.getpid())
    ids: set[tuple[int, int]] = set()
    inodes: set[int] = set()
    for pid in pids:
        base = PROC / pid
        try:
            if os.stat(base).st_uid != uid:
                continue
        except OSError as exc:
            if exc.errno in _SKIP_ERRNOS:
                continue
            return None
        try:
            _process(base, pid == me, ids, inodes)
        except _Unknown:
            return None
    return Live(frozenset(ids), frozenset(inodes), mounts)


def _held(info: os.stat_result, live: Live) -> bool:
    return (info.st_dev, info.st_ino) in live.ids or info.st_ino in live.inodes


def _mount_at_or_under(mounts: frozenset[str], path: Path) -> bool:
    forms = {os.path.abspath(path), os.path.realpath(path)}
    return any(m == form or m.startswith(form + "/") for m in mounts for form in forms)


def provably_removable(path: Path, fd: int, uid: int, root_dev: int, cutoff: float,
                       live: Live | None) -> bool:
    """The one judge, called in the scan and again under the candidate's lock.
    True only when every check positively says stale and unused; every error,
    unknown or missing signal returns False (keep). In order: a /proc and
    mountinfo read exists; the candidate is the uid's, on the device of the root
    it was found under; no mount point is at or under it; and it and every
    entry under it is listable, stat-able, on that device, held by no process
    (cwd, root, exe, fd or mapping), with max(mtime, ctime) at or before
    `cutoff`. Never follows a symlink."""
    try:
        if live is None:
            return False
        info = _fstat(fd)
        if info.st_uid != uid or info.st_dev != root_dev:
            return False
        if _mount_at_or_under(live.mounts, path):
            return False
        if _held(info, live) or _fresh_after(info, cutoff):
            return False
        stack = [str(path)]
        while stack:
            directory = stack.pop()
            try:
                names = os.listdir(directory)
            except OSError:
                return False  # Unknown contents: keep.
            for name in names:
                child = os.path.join(directory, name)
                try:
                    child_info = _lstat(child)
                except FileNotFoundError:
                    continue  # Gone since the listing.
                except OSError:
                    return False
                if child_info.st_dev != root_dev:
                    return False  # Never leave the root's filesystem, nor remove into another.
                if _held(child_info, live) or _fresh_after(child_info, cutoff):
                    return False
                if stat.S_ISDIR(child_info.st_mode):
                    stack.append(child)
        return True
    except Exception:  # noqa: BLE001 - anything unforeseen means keep.
        return False


def _open_dir(path: Path) -> int | None:
    """The candidate itself, never through a symlink; None (keep) on any error."""
    try:
        return os.open(path, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
    except OSError:
        return None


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


class Candidate(NamedTuple):
    match: Match
    root_dev: int
    cutoff: float


def _judged(path: Path, uid: int, root_dev: int, cutoff: float, live: Live | None) -> bool:
    fd = _open_dir(path)
    if fd is None:
        return False
    try:
        return provably_removable(path, fd, uid, root_dev, cutoff, live)
    finally:
        os.close(fd)


def _candidates(roots: list[Path], now: float, uid: int) -> list[Candidate]:
    """Every tree the predicate passes now. Rules 1, 2 and 4 apply under
    `roots[0]` only; rule 3 under every root. A root whose stat fails is skipped."""
    found: list[Candidate] = []
    live = live_state(uid)
    if not roots or live is None:
        return found
    user = _user_name(uid)
    for index, root in enumerate(roots):
        try:
            root_dev = os.stat(root).st_dev
        except OSError:
            continue
        shaped: list[tuple[str, int, Path]] = []
        if index == 0:
            for name in _listdir(root):
                rule = top_level_rule(name, user)
                if rule is not None:
                    shaped.append((rule[0], rule[1], root / name))
        shaped.extend(("claude-session", SESSION_STALE_SECONDS, path)
                      for path in session_dirs(root, uid))
        for rule_name, seconds, path in shaped:
            cutoff = now - seconds
            if _owned_dir(path, uid) is not None and _judged(path, uid, root_dev, cutoff, live):
                found.append(Candidate(Match(rule_name, path), root_dev, cutoff))
    return found


def stale_matches(roots: list[Path], now: float, uid: int) -> list[Match]:
    """Every tree this sweep may remove, as the scan judges it."""
    return [candidate.match for candidate in _candidates(roots, now, uid)]


def remove_tree(directory: Path, uid: int) -> tuple[bool, list[str]]:
    """Repair the uid's own dirs (a failed chmod is tolerated), then remove,
    collecting every error. True only when this call removed the candidate
    itself: no error names it and it is gone. A partial removal of a tree
    already proven stale is accepted."""
    def repair(path: str) -> None:
        try:
            info = _lstat(path)
            if stat.S_ISDIR(info.st_mode) and info.st_uid == uid:
                os.chmod(path, stat.S_IRWXU)
        except OSError:
            pass

    repair(str(directory))
    for root, dirs, _files in os.walk(directory, topdown=True, followlinks=False):
        for name in dirs:
            repair(os.path.join(root, name))
    failures: list[tuple[str, BaseException]] = []
    shutil.rmtree(directory, onexc=lambda _func, path, exc: failures.append((os.fspath(path), exc)))
    top_failed = any(path == str(directory) for path, _exc in failures)
    errors = [f"{path}: {exc}" for path, exc in failures]
    return (not top_failed and not os.path.lexists(directory)), errors


class SweepResult(NamedTuple):
    removed: list[Match]
    errors: list[str]


def _try_lock(fd: int) -> bool:
    try:
        fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
    except OSError:
        return False
    return True


def _remove_locked(candidate: Candidate, uid: int, errors: list[str]) -> bool:
    """Open, flock (another holder keeps it), re-prove under the lock, then remove."""
    path = candidate.match.path
    fd = _open_dir(path)
    if fd is None:
        return False
    try:
        if not _try_lock(fd):
            return False  # The tmpfiles.d convention: a locked dir is in use.
        live = live_state(uid)
        if not provably_removable(path, fd, uid, candidate.root_dev, candidate.cutoff, live):
            return False
        removed, failures = remove_tree(path, uid)
        errors.extend(failures)
        return removed
    finally:
        os.close(fd)


def sweep(roots: list[Path], now: float, uid: int, dry_run: bool) -> SweepResult | None:
    """With `dry_run`, the scan's matches. Else, under a whole-run flock on every
    root's own dir fd, taken in realpath order (no lock file, so a full temp dir
    still sweeps; every root, because a Codex lane's TMPDIR differs while both
    sweep the Claude temp root), each match removed and counted only when this
    process removed it. None when another holder has any root locked."""
    if dry_run:
        return SweepResult(stale_matches(roots, now, uid), [])
    if not roots:
        return SweepResult([], [])
    locks: list[int] = []
    try:
        for root in sorted(roots, key=os.path.realpath):
            try:  # A root may be a symlink (it is stat()ed the same way); a candidate never.
                lock = os.open(root, os.O_RDONLY | os.O_DIRECTORY)
            except OSError:
                return SweepResult([], [])  # A root that cannot be opened: remove nothing.
            locks.append(lock)
            if not _try_lock(lock):
                return None
        removed: list[Match] = []
        errors: list[str] = []
        for candidate in _candidates(roots, now, uid):
            if _remove_locked(candidate, uid, errors):
                removed.append(candidate.match)
        return SweepResult(removed, errors)
    finally:
        for lock in locks:
            os.close(lock)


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


def log_record(roots: list[Path], removed: int, uid: int, errors: int = 0) -> dict:
    return {"ts": datetime.now(timezone.utc).isoformat(),
            "source": "timer" if os.environ.get(SOURCE_ENV) == "timer" else "tick",
            "roots": [root_usage(root) for root in roots],
            "removed": removed,
            "errors": errors,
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
    result = sweep(roots, _clock(), uid, args.dry_run)
    if result is None:
        return 0  # Another run holds the sweep lock: it reports, this one does not.
    if args.dry_run:
        for match in result.removed:
            print(f"{match.rule}: {match.path}")
        where = ", ".join(str(root) for root in roots)
        print(f"tmp-sweep --dry-run: {len(result.removed)} stale owned match(es) under {where}")
        return 0
    if result.removed:
        print(f"tmp-sweep: removed {len(result.removed)}")
    if result.errors:
        print(f"tmp-sweep: {len(result.errors)} removal error(s), first: {result.errors[0]}",
              file=sys.stderr)
    try:
        append_log(log_record(roots, len(result.removed), uid, len(result.errors)), reap_log())
    except Exception as exc:  # noqa: BLE001 - a log error never fails the sweep.
        print(f"tmp-sweep: log not written: {exc}", file=sys.stderr)
    return 0

if __name__ == "__main__":
    sys.exit(main())
