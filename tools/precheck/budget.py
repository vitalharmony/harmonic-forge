#!/usr/bin/env python3
"""A shadow denial budget over the precheck gate's log (harmonic-forge#1770).

A run is the number of consecutive `refused` / `refused-backstop` rows for one
session and one registry effect key (tool, mode, class). A passing row on the
key (`precheck`, `allowed-receipt`, `allowed-override`, `ran-ok`) ends that
key's run; an `operator` prompt row (`tools/hooks/prompt_marker.py`) ends every
run in the session. A prompt row with any other reason (`injected:<class>`,
`headless`) ends nothing: those prompts were not typed by the operator.

Runs are derived from `decisions.jsonl` when they are read, never stored as
state of their own, so a crash cannot leave a stale count.

`shadow_check` runs on the refusal path, so it reads the log with ONE bounded
reverse read: lstat for a regular file, a non-blocking no-follow open, and
backward chunks under a byte cap and a wall-clock budget. Sticky-wicket F1448
ruled out an unbounded scan on every Bash call; this is one capped read, on a
refusal only (operator ruling on the #1770 pitch, 2026-12-08).

Shadow only: nothing here denies, stops or posts. It writes one
`budget-shadow` row (reason = run length) when a run is at least
`THRESHOLD` and the current run has none yet, through `decision_row.append`
with no tuid, so no per-call file is touched.

The shared `no-session` bucket pools unrelated processes and never receives a
prompt row, so it is never counted as a run; the report shows it on its own.
"""
from __future__ import annotations

import contextlib
import fcntl
import os
import stat
import time
from pathlib import Path

import decision_row

THRESHOLD = 3
#: The most bytes `shadow_check` reads back from the end of the log.
TAIL_MAX_BYTES = 2 * 1024 * 1024
#: The wall-clock budget for that read; the gate's own deadline is 5 s.
SCAN_BUDGET_S = 0.5
CHUNK = 64 * 1024
#: The same bucket `gate_receipt.NO_SESSION` names; spelled here so this module
#: imports nothing that pulls in the registry.
NO_SESSION = "no-session"
NO_SESSION_DIGEST = decision_row.digest(NO_SESSION)

REFUSED = frozenset({"refused", "refused-backstop"})
PASSING = frozenset({"precheck", "allowed-receipt", "allowed-override", "ran-ok"})
SHADOW = "budget-shadow"
PROMPT = "prompt"
OPERATOR = "operator"


def _key(row: dict) -> tuple:
    return (row.get("tool"), row.get("mode"), row.get("class"))


def _wellformed(row: object) -> bool:
    """A row whose fields the counter hashes or compares are strings (or absent).
    Anything else is skipped by both paths, never raised on (harmonic-forge#1770
    pass 1)."""
    if not isinstance(row, dict):
        return False
    return all(row.get(field) is None or isinstance(row.get(field), str)
               for field in ("session", "outcome", "tool", "mode", "class", "reason"))


def _ts(row: dict) -> float:
    ts = row.get("ts")
    return float(ts) if isinstance(ts, (int, float)) and not isinstance(ts, bool) else 0.0


def runs(rows: list[dict], since: float | None = None) -> dict:
    """Every finished and open run, oldest row first.

    `since` (harmonic-forge#1770 pass 1): runs are counted over every row given,
    and a run is reported when its last refusal is at or after `since`, so a run
    that straddles the report window keeps its full length; the no-session and
    prompt counts take rows at or after `since` only.

    Returns {"runs": {(tool, mode, class): [length, ...]}, "no_session": n,
    "sessions_without_prompt": n}: run lengths per key across sessions, the
    `no-session` bucket's refusal count, and how many sessions refused at
    least once but never wrote an operator prompt row (their runs have no
    prompt boundary)."""
    current: dict[tuple, int] = {}
    last: dict[tuple, float] = {}
    out: dict[tuple, list[int]] = {}
    no_session = 0
    refusing, prompted = set(), set()

    def close(session_key: tuple) -> None:
        length = current.pop(session_key, 0)
        ended = last.pop(session_key, 0.0)
        if length and (since is None or ended >= since):
            out.setdefault(session_key[1], []).append(length)

    for row in rows:
        if not _wellformed(row):
            continue
        session, outcome = row.get("session"), row.get("outcome")
        in_window = since is None or _ts(row) >= since
        if outcome == PROMPT:
            if row.get("reason") == OPERATOR and session:
                if in_window:
                    prompted.add(session)
                for open_key in [k for k in current if k[0] == session]:
                    close(open_key)
            continue
        if session == NO_SESSION_DIGEST:
            if outcome in REFUSED and in_window:
                no_session += 1
            continue
        session_key = (session, _key(row))
        if outcome in REFUSED:
            if in_window:
                refusing.add(session)
            current[session_key] = current.get(session_key, 0) + 1
            last[session_key] = _ts(row)
        elif outcome in PASSING:
            close(session_key)
    for open_key in list(current):
        close(open_key)
    return {"runs": out, "no_session": no_session,
            "sessions_without_prompt": len(refusing - prompted)}


def _tail_lines(path: Path, deadline: float):
    """Complete lines of `path`, newest first, within TAIL_MAX_BYTES and the
    deadline. Yields nothing for a file that is absent, not regular, or
    unreadable; stops silently at either bound."""
    info = os.lstat(path)
    if not stat.S_ISREG(info.st_mode):
        return
    fd = os.open(path, os.O_RDONLY | os.O_NONBLOCK | getattr(os, "O_NOFOLLOW", 0))
    try:
        end = os.fstat(fd).st_size
        floor = max(0, end - TAIL_MAX_BYTES)
        pos, carry = end, b""
        while pos > floor and time.monotonic() < deadline:
            size = min(CHUNK, pos - floor)
            pos -= size
            data = os.pread(fd, size, pos) + carry
            parts = data.split(b"\n")
            # The first part may be a line cut by the chunk boundary; keep it
            # for the next chunk unless this is the start of the file.
            carry = parts[0]
            for line in reversed(parts[1:]):
                # The deadline holds per row, not only per chunk (pass 1).
                if time.monotonic() >= deadline:
                    return
                if line:
                    yield line
        if pos == 0 and carry and time.monotonic() < deadline:
            yield carry
    finally:
        os.close(fd)


def _scan(path: Path, sid: str, key: tuple, deadline: float) -> tuple[int, float | None, set]:
    """(run length, the run's first refusal ts, the run marks of the shadow rows
    seen), newest-first until a boundary, the cap or the deadline."""
    import json  # noqa: PLC0415

    session = decision_row.digest(sid)
    run, first, marks = 0, None, set()
    for line in _tail_lines(path, deadline):
        try:
            row = json.loads(line)
        except Exception:  # noqa: BLE001 -- a bad line is skipped
            continue
        if not _wellformed(row) or row.get("session") != session:
            continue
        outcome = row.get("outcome")
        if outcome == PROMPT:
            if row.get("reason") == OPERATOR:
                break
            continue
        if _key(row) != key:
            continue
        if outcome in PASSING:
            break
        if outcome == SHADOW:
            marks.add(run_mark(row.get("reason")))
        elif outcome in REFUSED:
            run += 1
            first = _ts(row)
    return run, first, marks


def run_mark(reason: str | None) -> str | None:
    """The run a `budget-shadow` row's reason `<length>@<first ts>` names; None
    for a reason of any other shape."""
    if not reason or "@" not in reason:
        return None
    return reason.split("@", 1)[1]


def current_run(path: Path, sid: str, key: tuple, *, deadline: float | None = None) -> tuple[int, bool]:
    """(the session's current run on `key`, whether that run already has a
    `budget-shadow` row), read newest-first until a boundary, the cap or the
    deadline. A shadow row names its run by the timestamp of the run's first
    refusal (`<length>@<ts>`), so one written after a reset that landed between
    its scan and its append is not taken for the next run's (pass 1)."""
    deadline = time.monotonic() + SCAN_BUDGET_S if deadline is None else deadline
    run, first, marks = _scan(path, sid, key, deadline)
    return run, first is not None and repr(first) in marks


def shadow_check(store: Path, sid: str, tool: str | None, mode: str | None, klass: str | None,
                 *, deadline: float | None = None) -> int | None:
    """Write one `budget-shadow` row when this session's run on the key is at
    least THRESHOLD and has none yet; the run length written, else None.
    Called after the refusal row is logged. Never raises."""
    with contextlib.suppress(Exception):
        if not sid or sid == NO_SESSION or not tool or not mode:
            return None
        path = store / "decisions.jsonl"
        deadline = time.monotonic() + SCAN_BUDGET_S if deadline is None else deadline
        # One writer at a time reads and appends (pass 1): two refusals in
        # parallel would otherwise both see no shadow row and both write one.
        # Non-blocking within the deadline: a held lock past it skips the row.
        with open(store / "budget.lock", "a", encoding="utf-8") as lock:
            while True:
                try:
                    fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
                    break
                except BlockingIOError:
                    if time.monotonic() >= deadline:
                        return None
                    time.sleep(0.005)
            run, first, marks = _scan(path, sid, (tool, mode, klass), deadline)
            if run >= THRESHOLD and first is not None and repr(first) not in marks:
                decision_row.append(path, decision_row.row(
                    SHADOW, tool=tool, mode=mode, klass=klass, sid=sid, tuid=None,
                    reason=f"{run}@{first!r}"))
                return run
    return None
