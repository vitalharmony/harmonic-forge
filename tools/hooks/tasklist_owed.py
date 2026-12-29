#!/usr/bin/env python3
"""The owed task-list update store (harmonic-forge#1126 AC2).

A lane post, a merge, a PR or a close changes what an issue's task-list entry
must say. This module records that the change is owed; `tasklist_hold.py`'s
Stop hook refuses to end the turn until the entry has been rewritten. The
entry shape itself lives in `tasklist_hold.py`'s docstring, not here.

Modeled on `handoff_owed.py`: per-session files keyed on `CLAUDE_CODE_SESSION_ID`
(a Stop hook can never be blocked by another session's record), prune by mtime after
`PRUNE_AFTER_DAYS`, and `record()` never raises into a post that already succeeded.

Layout: `~/.cache/harmonic-forge/tasklist_owed/<session>/<KEY>.json`, one file per
issue key, holding `{key, kind, ts}`. Reforge epoch 4: a marker is cleared only by
`tasklist_hold.py`'s PostToolUse hook, when a successful TaskCreate or TaskUpdate
gives an entry carrying the key its subject; nothing compares task files to it.

`<session>/completed-<taskId>.json`, holding `{task, kind, ts}`, says that a
completed entry is still on the list (harmonic-forge#2141). It has no `key`, so
`markers()` never returns it and a subject rewrite never clears it: only
`completed_markers()` reads it, and `stop_decide` clears it.

A flock on the session's task directory serializes the PreToolUse sibling check,
and `<session>/.pending/<taskId>` records an entry whose removal was allowed on the
strength of a sibling until that update reports back, so a parallel call never
counts it as the survivor (epoch 3 pass 2, survivor 1).
"""
from __future__ import annotations

import fcntl
import json
import os
import re
import sys
import time
from contextlib import contextmanager
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
import repos  # noqa: E402

#: The operator's real marker store -- the one literal for it, which a test
#: process never writes (harmonic-forge#1257, the #907 guard applied here).
REAL_OWED_DIR = Path.home() / ".cache" / "harmonic-forge" / "tasklist_owed"
OWED_DIR = REAL_OWED_DIR
TESTING_ENV = "HARMONIC_FORGE_TESTING"
TASKS_DIR = Path.home() / ".claude" / "tasks"
PRUNE_AFTER_DAYS = 7
OPEN_STATUSES = ("pending", "in_progress")
_TASK_ID_RE = re.compile(r"[A-Za-z0-9_-]+")


def session_id() -> str:
    return os.environ.get("CLAUDE_CODE_SESSION_ID", "") or ""


def key_for(repo: str, issue: int | str) -> str | None:
    """`vitalharmony/hrse`, 12 -> `H12`, via the one prefix table
    (`batch_auth.REPO_PREFIXES`); None when it cannot be resolved."""
    try:
        sys.path.insert(0, str(Path(__file__).resolve().parent))
        import batch_auth  # noqa: PLC0415
    except Exception as exc:
        # harmonic-forge#1221 AC6: a resolver that cannot load is a failure, so it is named.
        print(f"[tasklist_owed] key resolver unavailable: {exc}", file=sys.stderr)
        return None
    try:
        key = batch_auth.issue_key(repo, issue)
    except Exception as exc:
        # issue_key returns None for an unknown repo and never raises for one,
        # so a raise here is a real failure (AC6).
        print(f"[tasklist_owed] key resolve failed for {repo}#{issue}: {exc}", file=sys.stderr)
        return None
    if key is None and batch_auth.REPO_PREFIXES_ERROR:  # harmonic-forge#1596: never silent
        print(f"[tasklist_owed] no key for {repo}#{issue}: projects.toml could not be read "
              f"({batch_auth.REPO_PREFIXES_ERROR})", file=sys.stderr)
    return key.upper() if key else None


def read_entries(session: str, tasks_dir: Path | None = None) -> list[dict]:
    """Every task entry of `session`, each with `_mtime`. Raises OSError when
    the directory or any `.json` entry cannot be read: a skipped entry would be
    judged absent, so the caller cannot judge and allows (reforge epoch 1).
    A session with no task directory has no entries (harmonic-forge#1445):
    a missing list is not an unreadable one."""
    base = (tasks_dir or TASKS_DIR) / session
    if not base.exists():
        return []
    entries = []
    for path in base.iterdir():
        if path.suffix != ".json":
            continue
        try:
            data = json.loads(path.read_text(encoding="utf-8"))
            mtime = path.stat().st_mtime
        except (OSError, ValueError) as exc:
            raise OSError(f"{path}: {exc}") from exc
        if isinstance(data, dict):
            data["_mtime"] = mtime
            entries.append(data)
    return entries


#: harmonic-forge#1477: the owners an open issue entry may name as
#: `metadata.owner`. One definition, read by the hold hook and the lane tick.
OWNERS = ("lane1", "lane2", "lane3", "operator", "ci", "bg")
SHARED_LIST_ENV = "CLAUDE_CODE_TASK_LIST_ID"


def valid_owner(metadata) -> bool:
    """True when `metadata` names a valid owner (and, for `bg`, a non-empty
    string `bg_ref`). The hook's write check and the tick's scan both call
    this, so they cannot disagree (sticky-wicket PATCH, harmonic-forge#1477)."""
    if not isinstance(metadata, dict):
        return False
    owner, bg_ref = metadata.get("owner"), metadata.get("bg_ref")
    return owner in OWNERS and (owner != "bg" or (isinstance(bg_ref, str) and bool(bg_ref.strip())))


def task_store(session: str) -> tuple[Path | None, str]:
    """The one resolver for a session's task store (harmonic-forge#1477).

    `(TASKS_DIR/<session>, "")`, or `(None, reason)` when the store cannot be
    named: no session, or a shared or team task list. Accepted limit (operator,
    2026-11-21): when CLAUDE_CODE_TASK_LIST_ID is set the list lives in a
    folder this repo cannot reliably name, so shared and team task lists are
    neither enforced by the hold hook nor scanned by the tick; each says so."""
    if os.environ.get(SHARED_LIST_ENV, "").strip():
        return None, f"shared task list ({SHARED_LIST_ENV}) unsupported"
    if not session:
        return None, "no session id"
    return TASKS_DIR / session, ""


def entry_key(entry: dict) -> str | None:
    match = repos.key_match(str(entry.get("subject") or ""))
    return f"{match.group(1)}{match.group(2)}" if match else None


def open_entries(entries: list[dict], key: str) -> list[dict]:
    return [e for e in entries if e.get("status") in OPEN_STATUSES and entry_key(e) == key]


def _dir(session: str) -> Path:
    return OWED_DIR / session


def _refuses_real_store() -> bool:
    """Whether this is a test process pointed at the operator's real store
    (`emit._refuses_real_store`'s rule, harmonic-forge#907/#1257). Both globals
    are read at call time, so a test that patches them is seen; an unresolvable
    path refuses rather than writes."""
    if not ("unittest" in sys.modules or os.environ.get(TESTING_ENV) == "1"):
        return False
    try:
        return Path(OWED_DIR).resolve() == Path(REAL_OWED_DIR).resolve()
    except OSError:
        return True


def record(key: str, kind: str, session: str | None = None,
           now: float | None = None) -> bool:
    """Record that `key`'s entry owes an update after `kind`. Never raises."""
    if _refuses_real_store():
        return False
    session = session_id() if session is None else session
    if not session:
        # No Stop hook can ever match an unkeyed marker; writing one would
        # only litter the store (and is what a test run, which unsets the
        # session id in run_tests.py, would otherwise do).
        return False
    # One marker per key, always overwritten; the latest wins. In capitals, as a task
    # entry writes it: a letter may be registered in lowercase (harmonic-forge#2033).
    key = key.upper()
    return _write(session, key, {"key": key, "kind": kind}, now)


def _write(session: str, name: str, marker: dict, now: float | None) -> bool:
    """The write is atomic: a killed hook leaves the old marker or the new one,
    never a truncated file read as no marker."""
    try:
        path = _dir(session) / f"{name}.json"
        path.parent.mkdir(parents=True, exist_ok=True)
        tmp = path.with_suffix(".json.tmp")
        tmp.write_text(json.dumps({**marker, "ts": now if now is not None else time.time()}),
                       encoding="utf-8")
        os.replace(tmp, path)
    except OSError:
        return False
    prune(now)
    return True


def record_completed(session: str, task_id: str, now: float | None = None) -> bool:
    """Record that completed entry `task_id` is still on the list. Never raises."""
    if _refuses_real_store() or not session or not _TASK_ID_RE.fullmatch(task_id):
        return False
    return _write(session, f"completed-{task_id}", {"task": task_id, "kind": "completed"}, now)


def record_post(repo: str, issue: int | str, kind: str) -> None:
    """The post scripts' call: resolve the key and record. Never raises, so a
    post that succeeded never reports a failure from here."""
    try:
        key = key_for(repo, issue)
        if key:
            record(key, kind)
    except Exception:
        pass


def _epoch(stamp: str) -> float:
    """A GitHub `created_at` (ISO-8601, `Z`) as a UTC epoch float."""
    from datetime import datetime  # noqa: PLC0415
    return datetime.fromisoformat(str(stamp).replace("Z", "+00:00")).timestamp()


def record_if_stale(repo: str, issue: int | str, kind: str, created_at: str,
                    session: str | None = None, tasks_dir: Path | None = None) -> bool:
    """harmonic-forge#1221: the belt's call for another lane's post. Records
    `key`'s marker only when this session holds an open entry for it that was
    last written before the post (AC1/AC2). Another account's key is left to the
    existing handling (AC4). Never raises; a failure is one stderr line (AC6)."""
    session = session_id() if session is None else session
    try:
        key = key_for(repo, issue)
        if not key or not session or repos.cross_account(key[0]):
            return False
        try:
            posted = _epoch(created_at)
        except (TypeError, ValueError) as exc:
            print(f"[tasklist_owed] {key}: unparseable created_at {created_at!r}: {exc}",
                  file=sys.stderr)
            return False
        try:
            held = open_entries(read_entries(session, tasks_dir), key)
        except OSError as exc:
            print(f"[tasklist_owed] {key}: task list unreadable: {exc}", file=sys.stderr)
            return False
        if not held or any(float(e.get("_mtime") or 0) >= posted for e in held):
            return False
        if not record(key, f"other-lane:{kind}", session):
            print(f"[tasklist_owed] {key}: marker write failed", file=sys.stderr)
            return False
        return True
    except Exception as exc:
        print(f"[tasklist_owed] record_if_stale failed: {exc}", file=sys.stderr)
        return False


def markers(session: str) -> list[dict]:
    return _read_markers(session, "*.json", "key")


def completed_markers(session: str) -> list[dict]:
    """The `record_completed` markers, which `markers` leaves out."""
    return _read_markers(session, "completed-*.json", "task")


def _read_markers(session: str, pattern: str, field: str) -> list[dict]:
    try:
        files = sorted(_dir(session).glob(pattern))
    except OSError:
        return []
    found = []
    for path in files:
        try:
            data = json.loads(path.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            continue
        if isinstance(data, dict) and data.get(field):
            found.append(data)
    return found


@contextmanager
def session_lock(session: str, tasks_dir: Path | None = None):
    """An exclusive lock over `session`'s sibling check, taken on the session's
    task directory itself (pass 1: a lock file of ours could be pruned while
    held, and a lock on an unlinked inode excludes nothing; this directory is
    Claude Code's and nothing here removes it). Raises OSError when it cannot
    be taken; the caller denies."""
    fd = os.open((tasks_dir or TASKS_DIR) / session, os.O_RDONLY | os.O_DIRECTORY)
    try:
        fcntl.flock(fd, fcntl.LOCK_EX)
        yield
    finally:
        os.close(fd)


def pending_removals(session: str) -> set[str]:
    """Task ids whose sibling-allowed removal has not yet reported back.
    Raises OSError on an unreadable record directory; a missing one is empty.
    Pass 1 (cross-family): no TTL. A record leaves only when that task's
    TaskUpdate reaches PostToolUse or PostToolUseFailure (`clear_pending`), so
    a removal held at a prompt never expires into a second survivor; a record
    whose report never arrives keeps denying sibling removals (fail closed);
    `prune` never drops one (pass 2 sticky PATCH)."""
    directory = _dir(session) / ".pending"
    if not directory.exists():
        return set()
    return {p.name for p in directory.iterdir()}


def clear_pending(session: str, task_id: str) -> None:
    try:
        (_dir(session) / ".pending" / task_id).unlink()
    except OSError:
        pass


def mark_pending(session: str, task_id: str, key: str = "") -> None:
    """Raises OSError; the caller denies rather than allow an unrecorded removal.
    The record holds the key the removal takes the entry away from (post-verdict:
    a rename away reports back as a subject change, not a status)."""
    directory = _dir(session) / ".pending"
    directory.mkdir(parents=True, exist_ok=True)
    (directory / task_id).write_text(key, encoding="utf-8")


def pending_key(session: str, task_id: str) -> str:
    try:
        return (_dir(session) / ".pending" / task_id).read_text(encoding="utf-8").strip()
    except OSError:
        return ""


def removal_reported(session: str, tool_input: dict) -> bool:
    """True when this TaskUpdate is the removal its pending record names: a
    completion or deletion, or a subject that no longer carries the record's key."""
    if tool_input.get("status") in ("completed", "deleted"):
        return True
    subject = tool_input.get("subject")
    if not isinstance(subject, str):
        return False
    key = pending_key(session, str(tool_input.get("taskId") or ""))
    return bool(key) and entry_key({"subject": subject}) != key


def clear(session: str, key: str) -> None:
    try:
        (_dir(session) / f"{key}.json").unlink()
    except OSError:
        pass


def clear_completed(session: str, task_id: str) -> None:
    clear(session, f"completed-{task_id}")


def prune(now: float | None = None) -> None:
    """Drop markers untouched for `PRUNE_AFTER_DAYS`, by each marker file's own
    mtime (an overwrite in place never touches its directory's), then any
    session directory left empty. Never raises."""
    cutoff = (now if now is not None else time.time()) - PRUNE_AFTER_DAYS * 86400
    try:
        dirs = [d for d in OWED_DIR.iterdir() if d.is_dir()]
    except OSError:
        return
    for directory in dirs:
        try:
            for path in directory.iterdir():
                if path.is_dir():
                    # Pass 2 (sticky PATCH): .pending records are never pruned;
                    # one left by a call that never reported only denies.
                    continue
                elif path.stat().st_mtime < cutoff:
                    path.unlink()
            directory.rmdir()
        except OSError:
            continue
