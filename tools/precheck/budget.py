#!/usr/bin/env python3
"""A shadow denial budget over the precheck gate's log (harmonic-forge#1770).

A run is the number of consecutive `refused` / `refused-backstop` rows for one
session and one registry effect key (tool, mode, class). A passing row on the
key (`precheck`, `allowed-receipt`, `allowed-override`, `ran-ok`) ends that
key's run, unless a refusal on the key carries the same `tuid`: that pass was
the precheck segment of the very command the gate then refused
(`kill_check.py run ... --validate && kill_check.py run ...`), not a retry
that succeeded. An `operator` prompt row (`tools/hooks/prompt_marker.py`) ends
every run in the session. A prompt row with any other reason
(`injected:<class>`, `headless`) ends nothing: those prompts were not typed by
the operator. `is_boundary` is the one rule both readers below apply.

Runs are derived from `decisions.jsonl` when they are read, never stored as
state of their own, so a crash cannot leave a stale count.

Run identity (the #1770 sticky-wicket REFORGE). A `budget-shadow` row is an
event computed exactly, not state to deduplicate: `decision_row.append`
returns the end offset of the refusal row it wrote, and `shadow_check` reads
backward from that offset, so rows other writers append after its own refusal
are never seen. It computes this refusal's position in its run and writes the
shadow row only when that position is exactly `THRESHOLD`. Of all the
refusals in one run, exactly one sits at position 3, so parallel refusals
write one row between them, and a run that continues past 3 writes no second
one, with no lock and no mark. A read that is cut short (the byte cap or the
deadline) before it reaches a boundary or the start of the log does not know
the position and writes nothing: the worst case is a missed row, never a
duplicate. `gate_report.py --budget` counts misses as unrecorded crossings.

`shadow_check` runs on the refusal path, so its read is bounded: lstat for a
regular file, a non-blocking no-follow open, and backward chunks under a byte
cap and a wall-clock budget. Sticky-wicket F1448 ruled out an unbounded scan
on every Bash call; this is one capped read, on a refusal only (operator
ruling on the #1770 pitch, 2026-12-08). It also stops as soon as the position
is known to be past `THRESHOLD`.

Shadow only: nothing here denies, stops or posts. The `budget-shadow` row
(reason = run length) goes through `decision_row.append` with no tuid, so no
per-call file is touched.

The shared `no-session` bucket pools unrelated processes and never receives a
prompt row, so it is never counted as a run; the report shows it on its own.
"""
from __future__ import annotations

import contextlib
import json
import math
import os
import stat
import time
from collections.abc import Iterator
from pathlib import Path

import decision_row

THRESHOLD = 3
#: The most bytes `shadow_check` reads back from its own refusal row.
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


def _text(value: object) -> bool:
    return isinstance(value, str) and bool(value)


def _wellformed(row: object) -> bool:
    """The one row filter both readers share (harmonic-forge#1770 pass 1 and
    pass 2 #7). Every row needs a finite numeric `ts` and string-or-absent
    text fields. A row the counter acts on needs more: a prompt row a
    session; a refusal, passing or shadow row a session and a full key
    (tool, mode, class). Anything else is skipped, never raised on."""
    if not isinstance(row, dict):
        return False
    ts = row.get("ts")
    if isinstance(ts, bool) or not isinstance(ts, (int, float)):
        return False
    try:
        if not math.isfinite(float(ts)):
            return False
    except OverflowError:  # a 401-digit integer (pass 2 #7)
        return False
    if not all(row.get(field) is None or isinstance(row.get(field), str)
               for field in ("session", "outcome", "tool", "mode", "class", "reason", "tuid")):
        return False
    outcome = row.get("outcome")
    if outcome == PROMPT:
        return _text(row.get("session"))
    if outcome in REFUSED or outcome in PASSING or outcome == SHADOW:
        return _text(row.get("session")) and all(_text(part) for part in _key(row))
    return True


def is_boundary(row: dict, session: str, key: tuple, refusal_tuids: set) -> bool:
    """Whether `row` ends `session`'s run on `key`. `refusal_tuids`: the
    hashed tuids of the refusals on that session and key that the reader
    knows of; a passing row carrying one of them is that refused command's
    own precheck segment, not a boundary (pass 2 #3). The gate logs a
    command's segments in order and stops at its first refusal, so that
    refusal is always written after the passing rows sharing its tuid."""
    if row.get("session") != session:
        return False
    outcome = row.get("outcome")
    if outcome == PROMPT:
        return row.get("reason") == OPERATOR
    if outcome not in PASSING or _key(row) != key:
        return False
    tuid = row.get("tuid")
    return tuid is None or tuid not in refusal_tuids


def runs(rows: list[dict], since: float | None = None) -> dict:
    """Every finished and open run, oldest row first.

    `since` (harmonic-forge#1770 pass 1): runs are counted over every row given,
    and a run is reported when its last refusal is at or after `since`, so a run
    that straddles the report window keeps its full length; the no-session and
    prompt counts take rows at or after `since` only.

    Returns {"runs": {(tool, mode, class): [length, ...]}, "unrecorded": n,
    "no_session": n, "sessions_without_prompt": n}: run lengths per key across
    sessions; how many reported runs reached THRESHOLD with no `budget-shadow`
    row for them (a shadow read cut short by its cap or deadline); the
    `no-session` bucket's refusal count; and how many sessions refused at
    least once but never wrote an operator prompt row (their runs have no
    prompt boundary)."""
    rows = [row for row in rows if _wellformed(row)]
    tuids: dict[tuple, set] = {}
    for row in rows:
        if row.get("outcome") in REFUSED and row.get("tuid") is not None:
            tuids.setdefault((row["session"], _key(row)), set()).add(row["tuid"])
    current: dict[tuple, int] = {}
    last: dict[tuple, float] = {}
    recorded: dict[tuple, bool] = {}
    #: Every closed run as [length, recorded, reported]; `closed` points at
    #: each session key's most recent one.
    history: list[list] = []
    closed: dict[tuple, list] = {}
    out: dict[tuple, list[int]] = {}
    no_session = 0
    refusing, prompted = set(), set()

    def close(session_key: tuple) -> None:
        length = current.pop(session_key, 0)
        ended = last.pop(session_key, 0.0)
        reported = bool(length) and (since is None or ended >= since)
        if reported:
            out.setdefault(session_key[1], []).append(length)
        if length:
            closed[session_key] = [length, recorded.pop(session_key, False), reported]
            history.append(closed[session_key])

    for row in rows:
        session, outcome = row.get("session"), row.get("outcome")
        in_window = since is None or row["ts"] >= since
        if outcome == PROMPT:
            if row.get("reason") == OPERATOR:
                if in_window:
                    prompted.add(session)
                for open_key in [k for k in current if k[0] == session]:
                    close(open_key)
            continue
        if session == NO_SESSION_DIGEST:
            if outcome in REFUSED and in_window:
                no_session += 1
            continue
        if session is None:
            continue
        key = _key(row)
        session_key = (session, key)
        if outcome in REFUSED:
            if in_window:
                refusing.add(session)
            current[session_key] = current.get(session_key, 0) + 1
            last[session_key] = row["ts"]
        elif outcome == SHADOW:
            # A shadow row lands after its third refusal, possibly after a
            # boundary another writer logged meanwhile: it covers the open run
            # if that has crossed, else the run that just closed.
            if current.get(session_key, 0) >= THRESHOLD and not recorded.get(session_key):
                recorded[session_key] = True
            elif session_key in closed and closed[session_key][0] >= THRESHOLD:
                closed[session_key][1] = True
        elif is_boundary(row, session, key, tuids.get(session_key, set())):
            close(session_key)
    for open_key in list(current):
        close(open_key)
    unrecorded = sum(1 for length, was_recorded, reported in history
                     if reported and length >= THRESHOLD and not was_recorded)
    return {"runs": out, "unrecorded": unrecorded, "no_session": no_session,
            "sessions_without_prompt": len(refusing - prompted)}


def _tail_lines(path: Path, end: int, deadline: float) -> Iterator[tuple[bytes, bool]]:
    """(line, complete) pairs of `path` read backward from offset `end`, newest
    first. Each line is yielded as `(line, False)`; the generator's last item
    is `(b"", True)` only when the read reached the start of the file, so a
    caller can tell a whole read from one cut by TAIL_MAX_BYTES or the
    deadline. Yields nothing for a file that is absent, not regular, or
    shorter than `end`."""
    info = os.lstat(path)
    if not stat.S_ISREG(info.st_mode):
        return
    fd = os.open(path, os.O_RDONLY | os.O_NONBLOCK | getattr(os, "O_NOFOLLOW", 0))
    try:
        if not stat.S_ISREG(os.fstat(fd).st_mode) or os.fstat(fd).st_size < end:
            return
        floor = max(0, end - TAIL_MAX_BYTES)
        pos, carry = end, b""
        while pos > floor:
            if time.monotonic() >= deadline:
                return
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
                    yield line, False
        if pos == 0 and time.monotonic() < deadline:
            if carry:
                yield carry, False
            yield b"", True
    finally:
        os.close(fd)


def position(path: Path, sid: str, key: tuple, end: int, *, deadline: float | None = None) -> int | None:
    """This refusal's position in its session's run on `key`: the refusal is
    the row ending at offset `end`. Counted backward until a boundary
    (`is_boundary`) or the start of the log. None when the position is not
    known exactly: the row at `end` is not that refusal, or the read was cut
    by its cap or deadline first. Stops early once the position is past
    THRESHOLD and returns THRESHOLD + 1 then, since nothing more is needed."""
    deadline = time.monotonic() + SCAN_BUDGET_S if deadline is None else deadline
    session = decision_row.digest(sid)
    count, tuids, first = 0, set(), True
    for line, complete in _tail_lines(path, end, deadline):
        if complete:
            return count or None
        try:
            row = json.loads(line)
        except Exception:  # noqa: BLE001 -- a bad line is skipped
            row = None
        ok = _wellformed(row)
        if first:
            first = False
            if not ok or row.get("session") != session or row.get("outcome") not in REFUSED \
                    or _key(row) != key:
                return None
        if not ok:
            continue
        if is_boundary(row, session, key, tuids):
            return count
        if row.get("session") == session and row.get("outcome") in REFUSED and _key(row) == key:
            count += 1
            if row.get("tuid") is not None:
                tuids.add(row["tuid"])
            if count > THRESHOLD:
                return count
    return None


def shadow_check(store: Path, sid: str, tool: str | None, mode: str | None, klass: str | None,
                 *, end: int | None, deadline: float | None = None) -> int | None:
    """Write one `budget-shadow` row when the refusal whose row ends at `end`
    is exactly the THRESHOLD-th of its run; THRESHOLD then, else None. Called
    after the refusal row is logged, with the offset `decision_row.append`
    returned. Never raises."""
    with contextlib.suppress(Exception):
        if end is None or not sid or sid == NO_SESSION or not tool or not mode or not klass:
            return None
        path = store / "decisions.jsonl"
        if position(path, sid, (tool, mode, klass), end, deadline=deadline) != THRESHOLD:
            return None
        decision_row.append(path, decision_row.row(
            SHADOW, tool=tool, mode=mode, klass=klass, sid=sid, tuid=None, reason=str(THRESHOLD)))
        return THRESHOLD
    return None
