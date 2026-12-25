#!/usr/bin/env python3
"""Which operator input is waiting for this turn to end (harmonic-forge#2140).

Claude Code writes a `queue-operation` record to the session transcript each
time input is queued or leaves the queue. This module rebuilds the queue from
those records and answers `waiting(...)`. Readers: `yield_to_operator.py`
(after each batch of tool calls) and the blocking Stop hooks, through
`yielding`.

State is one JSON file per session under `~/.claude/state/operator-queue/`:
the transcript's inode, the offset read so far, the entries still queued, the
ignore list and the per-entry batch counts. A call reads only the complete
lines added since the last one. A changed inode or a file shorter than the
offset starts again from zero; the ignore list and counts survive, because an
entry's id is its enqueue time plus a digest of its content. Queued text is
never stored, only that digest.

How a record changes the queue, over 14 days of local transcripts (2026-12-25):
  * `enqueue` adds an entry, with or without `content`.
  * `dequeue` carries no `content` and takes the oldest entry.
  * `remove` carries `content` and takes the matching entry. In 126 cases no
    entry matched, because the `enqueue` had carried no `content`; the oldest
    entry without content is taken then, else nothing. Without that rule 41
    entries read as waiting over 30 minutes after they were delivered; with
    it, 2.
  * `popAll` clears.

Anything else (an unknown operation, a line that is not a JSON object, a record
without its timestamp) means the format is not the one described here: the
session's queue then reads as empty until the transcript is replaced. No
function here raises to a hook.
"""
from __future__ import annotations

import fcntl
import hashlib
import json
import os
import re
import tempfile
import time
from collections.abc import Iterator
from contextlib import contextmanager
from datetime import datetime
from pathlib import Path
from typing import NamedTuple

STATE_ENV = "OPERATOR_QUEUE_DIR"
_SESSION_RE = re.compile(r"[A-Za-z0-9_-]+")


class Entry(NamedTuple):
    id: str
    enqueued_at: float


class _UnknownFormat(Exception):
    """The transcript does not hold the records this module knows."""


def loop_prompt() -> str:
    """The prompt the suspenders loop delivers, from the hook that enforces it."""
    from enforce_belt_arming import LOOP_CRON  # noqa: PLC0415  (a lane-only read)
    return str(LOOP_CRON["prompt"])


def _state_dir() -> Path:
    override = os.environ.get(STATE_ENV)
    return Path(override) if override else Path.home() / ".claude" / "state" / "operator-queue"


@contextmanager
def _locked(session_id: str) -> Iterator[Path]:
    """The session's state path, under its lock: the Stop hooks run in parallel."""
    if not _SESSION_RE.fullmatch(session_id or ""):
        raise ValueError("no usable session id")
    root = _state_dir()
    root.mkdir(parents=True, exist_ok=True)
    with open(root / f"{session_id}.lock", "a", encoding="utf-8") as handle:
        fcntl.flock(handle, fcntl.LOCK_EX)
        yield root / f"{session_id}.json"


def _load(path: Path) -> dict:
    try:
        state = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        state = None
    if not isinstance(state, dict):
        state = {}
    return {"inode": state.get("inode"), "offset": state.get("offset") or 0,
            "unknown": bool(state.get("unknown")), "entries": state.get("entries") or [],
            "ignored": state.get("ignored") or [], "batches": state.get("batches") or {}}


def _save(path: Path, state: dict) -> None:
    fd, tmp = tempfile.mkstemp(dir=path.parent, prefix=f"{path.stem}.")
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as handle:
            json.dump(state, handle)
        os.replace(tmp, path)
    except BaseException:
        Path(tmp).unlink(missing_ok=True)
        raise


def _is_operator(content: str | None, loop: str) -> bool:
    """Task notifications and agent messages start with `<`. An entry without
    content counts: scheduled prompts fire only while the session is idle."""
    return content is None or not (content.startswith("<") or content.strip() == loop)


def _digest(content: str | None) -> str | None:
    return None if content is None else hashlib.sha256(content.encode()).hexdigest()[:16]


def _apply(entries: list[dict], record: dict, loop: str) -> None:
    operation, content = record.get("operation"), record.get("content")
    if content is not None and not isinstance(content, str):
        raise _UnknownFormat(f"content is a {type(content).__name__}")
    digest = _digest(content)
    if operation == "enqueue":
        stamp = record["timestamp"]
        entries.append({"id": f"{stamp}|{digest or ''}", "digest": digest,
                        "ts": datetime.fromisoformat(stamp.replace("Z", "+00:00")).timestamp(),
                        "operator": _is_operator(content, loop)})
    elif operation == "popAll":
        entries.clear()
    elif operation in ("remove", "dequeue"):
        if digest is None:
            index = 0 if entries else None
        else:
            index = next((i for i, e in enumerate(entries) if e["digest"] == digest), None)
            if index is None:
                index = next((i for i, e in enumerate(entries) if e["digest"] is None), None)
        if index is not None:
            entries.pop(index)
    else:
        raise _UnknownFormat(f"operation {operation!r}")


def _advance(state: dict, transcript_path: str) -> None:
    """Apply every complete line added to the transcript since the last call."""
    with open(transcript_path, "rb") as handle:
        info = os.fstat(handle.fileno())
        if info.st_ino != state["inode"] or info.st_size < state["offset"]:
            state.update(inode=info.st_ino, offset=0, entries=[], unknown=False)
        if state["unknown"]:
            return
        handle.seek(state["offset"])
        loop = loop_prompt()
        try:
            for line in handle:
                if not line.endswith(b"\n"):
                    break  # still being written
                if not (line.startswith(b"{") and line.endswith(b"}\n")):
                    raise _UnknownFormat("a line is not a JSON object")
                if b'"queue-operation"' in line:
                    record = json.loads(line)
                    if record.get("type") == "queue-operation":
                        _apply(state["entries"], record, loop)
                state["offset"] += len(line)
        except (_UnknownFormat, ValueError, KeyError, AttributeError):
            state.update(unknown=True, entries=[])


def _waiting(state: dict) -> list[Entry]:
    found = [Entry(e["id"], e["ts"]) for e in state["entries"]
             if e["operator"] and e["id"] not in state["ignored"]]
    return sorted(found, key=lambda e: e.enqueued_at)


def waiting(session_id: str, transcript_path: str | None, now: float | None = None,
            min_age: float | None = None) -> list[Entry]:
    """Operator input waiting, oldest first, at any age or queued at least
    `min_age` seconds before `now`; [] on any failure."""
    try:
        with _locked(session_id) as path:
            state = _load(path)
            _advance(state, transcript_path or "")
            _save(path, state)
        now = time.time() if now is None else now
        return [e for e in _waiting(state) if min_age is None or now - e.enqueued_at >= min_age]
    except Exception:  # noqa: BLE001 - AC7: a hook does nothing rather than fail
        return []


def yielding(payload: dict) -> bool:
    """True when a lane session's turn may end because operator input waits, at
    any age. Each blocking Stop hook asks this before it prints a block; it
    clears no marker and no owed state."""
    if not os.environ.get("LANE"):
        return False
    return bool(waiting(payload.get("session_id") or "", payload.get("transcript_path")))


def count_batch(session_id: str, entry_id: str, counts: bool) -> int:
    """How many counted batches have run since the first instruction about
    `entry_id`; the call that gives that first instruction returns 0. The count
    is saved, so it carries over turns. Raises when it cannot be saved."""
    with _locked(session_id) as path:
        state = _load(path)
        live = {e["id"] for e in state["entries"]}
        batches = {k: v for k, v in state["batches"].items() if k in live}
        if entry_id not in batches:
            batches[entry_id] = 0
        elif counts:
            batches[entry_id] += 1
        state["batches"] = batches
        _save(path, state)
        return batches[entry_id]


def ignore(session_id: str, entry_id: str) -> None:
    """Never return `entry_id` again: it has ended one turn, and an entry this
    parser never sees removed must not end every turn or hold every Stop hook
    off for the rest of the session. Raises when it cannot be saved."""
    with _locked(session_id) as path:
        state = _load(path)
        if entry_id not in state["ignored"]:
            state["ignored"].append(entry_id)
        _save(path, state)
