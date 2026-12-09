#!/usr/bin/env python3
"""A shadow denial budget over the precheck gate's log (harmonic-forge#1770).

A run is the number of consecutive `refused` / `refused-backstop` rows for one
session and one registry effect key (tool, mode, class). A passing row on the
key (`precheck`, `allowed-receipt`, `allowed-override`, `ran-ok`) ends that
key's run, unless a refusal in the session, on any key, carries the same
`tuid`: that pass was the precheck segment of the very command the gate then
refused (`kill_check.py run ... --validate && kill_check.py run ...`), not a
retry that succeeded. An `operator` prompt row (`tools/hooks/prompt_marker.py`)
ends every run in the session. A prompt row with any other reason
(`injected:<class>`, `headless`) ends nothing: those prompts were not typed by
the operator. `is_boundary` is that rule, and `_walk` is the one place a
refusal's position is decided from it: the online scan (`position`) and the
report (`positions`, `runs`) both call `_walk` over the rows before the
refusal, so they cannot disagree (#1770 reforge pass 1).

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
import math
import os
import stat
import time
from collections.abc import Iterable, Iterator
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
    hashed tuids of the session's refusals, on any key, that the reader has
    passed between `row` and the refusal it is placing; a passing row carrying
    one of them is that refused command's own precheck segment, not a boundary
    (pass 2 #3), whichever key the command was refused on (reforge pass 1 #5).
    The gate logs a command's segments in order and stops at its first
    refusal, so that refusal is always written after the passing rows sharing
    its tuid."""
    if row.get("session") != session:
        return False
    outcome = row.get("outcome")
    if outcome == PROMPT:
        return row.get("reason") == OPERATOR
    if outcome not in PASSING or _key(row) != key:
        return False
    tuid = row.get("tuid")
    return tuid is None or tuid not in refusal_tuids


def _walk(items: Iterable[tuple[object, bool]], session: str | None, key: tuple,
          limit: int | None = None) -> int | None:
    """The one place a refusal's position in its run is decided (reforge
    pass 1: `position()` and `runs()` both call it, so the two readers cannot
    disagree). `items` yields `(row, complete)` newest first, starting at the
    refusal being placed; `row` is None for a line that did not parse, and
    `complete` is True only on a last item marking the start of the log.
    Counted backward through `is_boundary` from that refusal's own row, so
    only rows written before it are ever evidence. None when the first row
    is not a refusal by `session` on `key`, or the items end (a cut read)
    before a boundary or the start of the log. Past `limit` the count is
    returned at once."""
    count, tuids, first = 0, set(), True
    for row, complete in items:
        if complete:
            return count or None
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
        if row.get("session") == session and row.get("outcome") in REFUSED:
            if row.get("tuid") is not None:
                tuids.add(row["tuid"])
            if _key(row) == key:
                count += 1
                if limit is not None and count > limit:
                    return count
    return None


def positions(rows: list[dict]) -> dict[int, int]:
    """Every refusal's position in its run, by index into `rows` (oldest
    first): what `position()` returns reading back from that refusal's row
    with no cap and no deadline (`_walk` with no limit). The no-session
    bucket is never placed."""
    by_session: dict[str, list[int]] = {}
    for index, row in enumerate(rows):
        if _wellformed(row) and _text(row.get("session")):
            by_session.setdefault(row["session"], []).append(index)
    out: dict[int, int] = {}
    for session, indices in by_session.items():
        if session == NO_SESSION_DIGEST:
            continue
        for n, index in enumerate(indices):
            row = rows[index]
            if row.get("outcome") not in REFUSED:
                continue
            earlier = [(rows[i], False) for i in reversed(indices[:n + 1])]
            found = _walk([*earlier, (None, True)], session, _key(row))
            if found is not None:
                out[index] = found
    return out


def runs(rows: list[dict], since: float | None = None) -> dict:
    """Every finished and open run, oldest row first, built from `positions()`
    with no boundary rule of its own (reforge pass 1 #1, #4). A refusal whose
    position is not past the previous refusal's on its session and key
    starts a new run (a boundary came between them, as that refusal's own
    read saw it); a run's length is the position of its last refusal, the
    number the budget acts on.

    `since` (harmonic-forge#1770 pass 1): runs are counted over every row given,
    and a run is reported when its last refusal is at or after `since`, so a run
    that straddles the report window keeps its full length. The no-session and
    refusing-session counts take rows at or after `since` only; an operator
    prompt anywhere in the rows counts for its session (reforge pass 1 #14).

    Shadow rows (reforge pass 1 #2, #9): a `budget-shadow` row is written by
    the refusal at exactly position THRESHOLD, after that refusal's row. Each
    is matched to the most recent crossing (a refusal at position THRESHOLD)
    on its session and key that precedes it and has no row yet, so one shadow
    row credits one crossing and a crossing at most one shadow row, however
    late the row lands.

    Returns {"runs": {(tool, mode, class): [length, ...]}, "unrecorded": n,
    "no_session": n, "sessions_without_prompt": n}: run lengths per key across
    sessions; how many reported runs reached THRESHOLD with no `budget-shadow`
    row credited to them (a shadow read cut short by its cap or deadline, or a
    run with no refusal at exactly THRESHOLD); the `no-session` bucket's
    refusal count; and how many sessions refused at least once in the window
    but never wrote an operator prompt row (their runs have no prompt
    boundary)."""
    rows = [row for row in rows if _wellformed(row)]
    placed = positions(rows)
    #: Each run as [key, [length, last ts, recorded]]; `latest` is a session key's newest.
    history: list[list] = []
    latest: dict[tuple, list] = {}
    crossings: dict[tuple, list[list]] = {}
    no_session = 0
    refusing, prompted = set(), set()
    for index, row in enumerate(rows):
        session, outcome = row.get("session"), row.get("outcome")
        in_window = since is None or row["ts"] >= since
        if outcome == PROMPT:
            if row.get("reason") == OPERATOR:
                prompted.add(session)
            continue
        if session == NO_SESSION_DIGEST:
            if outcome in REFUSED and in_window:
                no_session += 1
            continue
        session_key = (session, _key(row))
        if outcome in REFUSED:
            if in_window:
                refusing.add(session)
            pos = placed.get(index)
            if pos is None:
                continue
            run = latest.get(session_key)
            if run is None or pos <= run[0]:
                run = [0, 0.0, False]
                latest[session_key] = run
                history.append([session_key[1], run])
            run[0], run[1] = pos, row["ts"]
            if pos == THRESHOLD:
                crossings.setdefault(session_key, []).append(run)
        elif outcome == SHADOW and crossings.get(session_key):
            crossings[session_key].pop()[2] = True
    out: dict[tuple, list[int]] = {}
    unrecorded = 0
    for key, (length, ended, recorded) in history:
        if since is not None and ended < since:
            continue
        out.setdefault(key, []).append(length)
        if length >= THRESHOLD and not recorded:
            unrecorded += 1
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
    the row ending at offset `end`. `_walk` over the bounded backward read,
    each line parsed by `decision_row.parse_line` exactly as the report
    parses it (reforge pass 1 #13). None when the position is not known
    exactly: the row at `end` is not that refusal, or the read was cut by its
    cap or deadline first. Stops early once the position is past THRESHOLD
    and returns THRESHOLD + 1 then, since nothing more is needed."""
    deadline = time.monotonic() + SCAN_BUDGET_S if deadline is None else deadline
    items = ((None, True) if complete else (decision_row.parse_line(line), False)
             for line, complete in _tail_lines(path, end, deadline))
    return _walk(items, decision_row.digest(sid), key, limit=THRESHOLD)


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
        deadline = time.monotonic() + SCAN_BUDGET_S if deadline is None else deadline
        if position(path, sid, (tool, mode, klass), end, deadline=deadline) != THRESHOLD:
            return None
        # The deadline bounds the write as well as the read, and the row
        # counts as written only when the append says so (reforge pass 1 #12).
        if time.monotonic() >= deadline:
            return None
        written = decision_row.append(path, decision_row.row(
            SHADOW, tool=tool, mode=mode, klass=klass, sid=sid, tuid=None, reason=str(THRESHOLD)),
            regular_only=True)
        return THRESHOLD if written is not None else None
    return None
