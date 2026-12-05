#!/usr/bin/env python3
"""Remove the user's stale temp trees and log the top inode consumers (harmonic-forge#1600, #1653).

Two roots: the real temp dir and `~/.cache/claude-tmp` (the launcher sibling's
`CLAUDE_CODE_TMPDIR`), de-duplicated by realpath. Four rules, each a directory per
`os.lstat` (never a symlink), owned by the current user, and removed only when
`provably_removable` positively proves it stale (harmonic-forge#1653). That one
predicate is False on every error, unknown or missing signal. It runs in the
scan and again under the candidate's own flock right before removal: everything
on the root's device, no mount point at or under it, every entry listable and
stat-able, and no entry's max(mtime, ctime) within the rule's threshold.

The REFORGE (harmonic-forge#1653, operator ruling D3): a tree goes only on a
positive signal, the producer's released lease or a loss the operator or the
vendor accepted. Liveness is never inferred by watching other processes: there
is no /proc process scan. A candidate another holder has flocked is in use and
kept (the tmpfiles.d convention); that is rule 2's lease, probed at the candidate
and every directory under it, so a leased run root nested in an aged tree keeps
it. A run holds a flock on every root's dir fd. An unreadable mountinfo, at the
scan or at a candidate's locked recheck, makes the run blind: it removes nothing
more, logs `blind` and prints one stderr line. Residuals: a long-lived
process whose `mkdtemp` tree goes unwritten past 2 h loses it (D4); removal is
path-based after the locked recheck (good faith); a holder of a root's flock
delays the sweep for as long as it holds it.

1. `mkdtemp`: a top-level `tmp` + 8 of `[a-z0-9_]`, 2 h.
2. `hf-test-run`: a top-level `hf-test-run-*` (tools/run_tests.py's run root), 2 h
   and unflocked: `contained_tempdir` holds LOCK_SH on it for the run's whole
   life, and the kernel drops that lease on any exit, SIGKILL included.
3. `claude-session`: `claude-<uid>/<project>/<session>` under either root, where the
   project name starts with `-` and the session name is a UUID, 24 h. Nothing else
   under `claude-<uid>` (`bundled-skills`, `bash-edit-diff`, `mypy-cache`) is a candidate.
   Known residual: a session idle over 24 h loses its scratchpad and task output.
4. `regenerable-cache`: a top-level `node-compile-cache`, 2 h (Node recreates it).
   `pytest-of-<user>` is never a candidate: pytest keeps its own retention.

Each run that is not `--dry-run` appends one JSON line under a lock to `REAP_LOG`,
kept to its last `LOG_MAX_LINES`, naming the top 10 inode consumers. Stdlib only,
never probing temp space: it must run with /tmp full. Prints `tmp-sweep: removed N`
only when N > 0; `--dry-run` lists each match a real run would remove (rule 2's
lease probe included, its locks released at once) with its rule, removes nothing,
and reports a blind scan on stderr instead of a match count."""
from __future__ import annotations

import argparse
import fcntl
import heapq
import json
import os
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
#: The run log's `blind` value when the mount table cannot be read.
BLIND_MOUNTINFO = "mountinfo unreadable or unparseable"
#: Starts the `blind` value when a dir the sweep lists cannot be read.
BLIND_ROOT = "root unreadable"
BLIND_DIR = "session dir unreadable"


def _unread(kind: str, path: Path, exc: OSError) -> str:
    return f"{kind}: {path}: {exc.strerror or exc}"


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


_OCTAL = re.compile(r"\\([0-7]{3})")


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


def _mount_at_or_under(mounts: frozenset[str], path: Path) -> bool:
    forms = {os.path.abspath(path), os.path.realpath(path)}
    return any(m == form or m.startswith(form + "/") for m in mounts for form in forms)


def provably_removable(path: Path, fd: int, uid: int, root_dev: int, cutoff: float,
                       mounts: frozenset[str] | None) -> bool:
    """The one judge, called in the scan and again under the candidate's lock.
    True only when every check positively says stale; every error, unknown or
    missing signal returns False (keep). In order: a mountinfo read exists; the
    candidate is the uid's, on the device of the root it was found under; no
    mount point is at or under it; and it and every entry under it is listable,
    stat-able, on that device, with max(mtime, ctime) at or before `cutoff`.
    Never follows a symlink. Whether a holder has it flocked is the caller's."""
    try:
        if mounts is None:
            return False
        info = _fstat(fd)
        if info.st_uid != uid or info.st_dev != root_dev:
            return False
        if _mount_at_or_under(mounts, path):
            return False
        if _fresh_after(info, cutoff):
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
                if _fresh_after(child_info, cutoff):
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
    """Distinct inodes in the tree (the root included), by (st_dev, st_ino), so
    hard links to one inode count once; the same walk: no symlink, one device."""
    try:
        info = _lstat(path)
    except OSError:
        return 0
    seen = {(info.st_dev, info.st_ino)}
    if not stat.S_ISDIR(info.st_mode):
        return len(seen)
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
            seen.add((child_info.st_dev, child_info.st_ino))
            if stat.S_ISDIR(child_info.st_mode) and child_info.st_dev == info.st_dev:
                stack.append(child)
    return len(seen)


def top_level_rule(name: str) -> tuple[str, int] | None:
    """Rules 1, 2 and 4: a top-level name's rule and threshold, or None."""
    if NAME.fullmatch(name):
        return "mkdtemp", STALE_SECONDS
    if name.startswith(HF_TEST_RUN_PREFIX):
        return "hf-test-run", STALE_SECONDS
    if name == "node-compile-cache":
        return "regenerable-cache", STALE_SECONDS
    return None


def _session_level(path: Path, uid: int, unread: list[str]) -> list[str]:
    """The names in one rule-3 level, when it is the uid's real dir. Gone or not
    ours is silent; any other error is recorded in `unread`, never read as empty."""
    try:
        info = _lstat(path)
        if not (stat.S_ISDIR(info.st_mode) and info.st_uid == uid):
            return []
        return sorted(os.listdir(path))
    except FileNotFoundError:
        return []
    except OSError as exc:
        unread.append(_unread(BLIND_DIR, path, exc))
        return []


def session_dirs(root: Path, uid: int, unread: list[str] | None = None) -> list[Path]:
    """Rule 3's shape: `claude-<uid>/<-project>/<uuid>`, each level a real dir, never a symlink."""
    unread = [] if unread is None else unread
    found: list[Path] = []
    base = root / f"claude-{uid}"
    for project in _session_level(base, uid, unread):
        if not project.startswith("-"):
            continue
        project_dir = base / project
        found.extend(project_dir / session for session in _session_level(project_dir, uid, unread)
                     if SESSION.fullmatch(session))
    return found


class Candidate(NamedTuple):
    match: Match
    root_dev: int
    cutoff: float


def _judged(path: Path, uid: int, root_dev: int, cutoff: float,
            mounts: frozenset[str] | None) -> bool:
    fd = _open_dir(path)
    if fd is None:
        return False
    try:
        return provably_removable(path, fd, uid, root_dev, cutoff, mounts)
    finally:
        os.close(fd)


def _candidates(roots: list[Path], now: float, uid: int,
                mounts: frozenset[str] | None, unread: list[str] | None = None,
                skip: frozenset[Path] = frozenset()) -> list[Candidate]:
    """Every tree the predicate passes now. Rules 1, 2 and 4 apply under
    `roots[0]` only; rule 3 under every root. A root or rule-3 dir that cannot be
    read is named in `unread`; the rest are still swept. One candidate that cannot
    be read is just kept. `skip` holds roots already named there."""
    unread = [] if unread is None else unread
    found: list[Candidate] = []
    if not roots or mounts is None:
        return found
    for index, root in enumerate(roots):
        if root in skip:
            continue
        try:
            root_dev = os.stat(root).st_dev
            names = sorted(os.listdir(root))
        except OSError as exc:
            unread.append(_unread(BLIND_ROOT, root, exc))
            continue
        shaped: list[tuple[str, int, Path]] = []
        if index == 0:
            for name in names:
                rule = top_level_rule(name)
                if rule is not None:
                    shaped.append((rule[0], rule[1], root / name))
        shaped.extend(("claude-session", SESSION_STALE_SECONDS, path)
                      for path in session_dirs(root, uid, unread))
        for rule_name, seconds, path in shaped:
            cutoff = now - seconds
            if _owned_dir(path, uid) is not None and _judged(path, uid, root_dev, cutoff, mounts):
                found.append(Candidate(Match(rule_name, path), root_dev, cutoff))
    return found


def stale_matches(roots: list[Path], now: float, uid: int) -> list[Match]:
    """Every tree this sweep may remove, as the scan judges it."""
    return [candidate.match for candidate in _candidates(roots, now, uid, read_mounts())]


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
    #: Why this run could not see the mount table (it then stopped removing), else None.
    blind: str | None = None
    #: Roots and rule-3 dirs that could not be read; the rest were swept.
    unread: tuple[str, ...] = ()


def _try_lock(fd: int) -> bool:
    try:
        fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
    except OSError:
        return False
    return True


def _lease_held(path: Path, fd: int) -> bool:
    """Rule 2's lease, the tmpfiles.d convention: True (keep) when another holder
    has the candidate, or any directory under it, flocked. `fd`'s LOCK_EX stays
    with the caller's fd; each descendant is probed with a non-blocking LOCK_EX
    released at once, so a live run's hf-test-run root nested in an aged tree
    keeps that tree. Fails closed: any error listing, stat-ing or opening a
    directory counts as held. Never follows a symlink."""
    if not _try_lock(fd):
        return True
    stack = [str(path)]
    while stack:
        directory = stack.pop()
        try:
            names = os.listdir(directory)
        except OSError:
            return True
        for name in names:
            child = os.path.join(directory, name)
            try:
                child_info = _lstat(child)
            except FileNotFoundError:
                continue
            except OSError:
                return True
            if not stat.S_ISDIR(child_info.st_mode):
                continue
            sub = _open_dir(Path(child))
            if sub is None:
                return True
            try:
                if not _try_lock(sub):
                    return True
            finally:
                os.close(sub)
            stack.append(child)
    return False


def _leased_now(path: Path) -> bool:
    """`--dry-run`'s rule 2: the same probe, every lock released before it returns."""
    fd = _open_dir(path)
    if fd is None:
        return True
    try:
        return _lease_held(path, fd)
    finally:
        os.close(fd)


#: `_remove_locked`'s outcomes.
REMOVED, KEPT, BLIND = "removed", "kept", "blind"


def _remove_locked(candidate: Candidate, uid: int, errors: list[str]) -> str:
    """Open, flock and probe the lease (a holder of it or of any dir under it
    keeps it: rule 2), re-prove under the lock, then remove. BLIND when the
    recheck's mountinfo read fails: kept, and the run reports it."""
    path = candidate.match.path
    fd = _open_dir(path)
    if fd is None:
        return KEPT
    try:
        if _lease_held(path, fd):
            return KEPT  # The tmpfiles.d convention: a locked dir is in use.
        mounts = read_mounts()
        if mounts is None:
            return BLIND
        if not provably_removable(path, fd, uid, candidate.root_dev, candidate.cutoff, mounts):
            return KEPT
        removed, failures = remove_tree(path, uid)
        errors.extend(failures)
        return REMOVED if removed else KEPT
    finally:
        os.close(fd)


def sweep(roots: list[Path], now: float, uid: int, dry_run: bool) -> SweepResult | None:
    """With `dry_run`, the scan's matches that rule 2's lease probe also passes,
    every probe lock released at once, or `blind` when mountinfo cannot be read:
    what a real run would remove. Else, under a whole-run flock on every
    root's own dir fd, taken in realpath order (no lock file, so a full temp dir
    still sweeps; every root, because a Codex lane's TMPDIR differs while both
    sweep the Claude temp root), each match removed and counted only when this
    process removed it. None when another holder has any root locked. An
    unreadable mountinfo removes nothing and names the reason in `blind`; one
    unreadable at a candidate's locked recheck keeps it, stops the run and is
    reported the same way. A root or rule-3 dir that cannot be read is skipped
    and named in `unread` while the rest are swept: a run reports clean only when
    it read every dir it lists."""
    unread: list[str] = []
    if dry_run:
        mounts = read_mounts()
        if mounts is None:
            return SweepResult([], [], BLIND_MOUNTINFO)
        return SweepResult([candidate.match for candidate in
                            _candidates(roots, now, uid, mounts, unread)
                            if not _leased_now(candidate.match.path)], [], None, tuple(unread))
    if not roots:
        return SweepResult([], [])
    locks: list[int] = []
    skip: set[Path] = set()
    try:
        for root in sorted(roots, key=os.path.realpath):
            try:  # A root may be a symlink (it is stat()ed the same way); a candidate never.
                lock = os.open(root, os.O_RDONLY | os.O_DIRECTORY)
            except OSError as exc:
                unread.append(_unread(BLIND_ROOT, root, exc))
                skip.add(root)
                continue
            locks.append(lock)
            if not _try_lock(lock):
                return None
        mounts = read_mounts()
        if mounts is None:
            return SweepResult([], [], BLIND_MOUNTINFO, tuple(unread))
        removed: list[Match] = []
        errors: list[str] = []
        for candidate in _candidates(roots, now, uid, mounts, unread, frozenset(skip)):
            outcome = _remove_locked(candidate, uid, errors)
            if outcome == BLIND:
                return SweepResult(removed, errors, BLIND_MOUNTINFO, tuple(unread))
            if outcome == REMOVED:
                removed.append(candidate.match)
        return SweepResult(removed, errors, None, tuple(unread))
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


def log_record(roots: list[Path], removed: int, uid: int, errors: int = 0,
               blind: str | None = None) -> dict:
    return {"ts": datetime.now(timezone.utc).isoformat(),
            "source": "timer" if os.environ.get(SOURCE_ENV) == "timer" else "tick",
            "roots": [root_usage(root) for root in roots],
            "removed": removed,
            "errors": errors,
            "blind": blind,
            "top": top_consumers(roots, uid)}


class LogTrimError(Exception):
    """The run's line was appended; only the `LOG_MAX_LINES` trim failed."""


def append_log(record: dict, log: Path) -> None:
    """Append one line under an exclusive lock, then keep only the last
    `LOG_MAX_LINES`. A failed append raises its own error; a failed trim after a
    good append raises `LogTrimError`, so the caller never calls a written line
    unwritten."""
    log.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
    with open(log.parent / f"{log.name}.lock", "a", encoding="utf-8") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX)
        try:
            with open(log, "a+b") as handle:
                # A truncated last line never swallows this record.
                if handle.seek(0, os.SEEK_END):
                    handle.seek(-1, os.SEEK_END)
                    if handle.read(1) != b"\n":
                        handle.write(b"\n")
                handle.write((json.dumps(record, sort_keys=True) + "\n").encode("utf-8"))
            try:
                _trim_log(log)
            except Exception as exc:  # noqa: BLE001 - the append already landed.
                raise LogTrimError(str(exc)) from exc
        finally:
            fcntl.flock(lock, fcntl.LOCK_UN)


def _trim_log(log: Path) -> None:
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


def _print_unread(unread: tuple[str, ...]) -> None:
    if unread:
        print(f"tmp-sweep: blind, skipped: {'; '.join(unread)}", file=sys.stderr)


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
        if result.blind:
            print(f"tmp-sweep --dry-run: blind, listed nothing: {result.blind}", file=sys.stderr)
            return 0
        _print_unread(result.unread)
        for match in result.removed:
            print(f"{match.rule}: {match.path}")
        where = ", ".join(str(root) for root in roots)
        print(f"tmp-sweep --dry-run: {len(result.removed)} stale owned match(es) under {where}")
        return 0
    if result.removed:
        print(f"tmp-sweep: removed {len(result.removed)}")
    if result.blind:
        more = " more" if result.removed else ""
        print(f"tmp-sweep: blind, removed nothing{more}: {result.blind}", file=sys.stderr)
    _print_unread(result.unread)
    if result.errors:
        print(f"tmp-sweep: {len(result.errors)} removal error(s), first: {result.errors[0]}",
              file=sys.stderr)
    try:
        append_log(log_record(roots, len(result.removed), uid, len(result.errors),
                              "; ".join(filter(None, (result.blind, *result.unread))) or None),
                   reap_log())
    except LogTrimError as exc:
        print(f"tmp-sweep: log written, not trimmed: {exc}", file=sys.stderr)
    except Exception as exc:  # noqa: BLE001 - a log error never fails the sweep.
        print(f"tmp-sweep: log not written: {exc}", file=sys.stderr)
    return 0

if __name__ == "__main__":
    sys.exit(main())
