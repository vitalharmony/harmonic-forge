#!/usr/bin/env python3
"""The start gate: a message that opens with a start time is stored durably
and run at that time, surviving `/clear` (harmonic-forge#1835).

Root cause (issue body, Problem): "a `/clear` or restart before the start
time loses the instruction, since nothing durable holds it". Prose rule
R-0446 asked the session itself to be the store; harmonic-forge#1766's
sticky-wicket verdict deferred it here. The model is POSIX at(1): the job is
stored, then run in a separate invocation, so it outlives the submitter.

Two entry modes, chosen by the payload's `hook_event_name`:

- `prompt` (UserPromptSubmit). Only the first NON-BLANK line decides, found
  as FORCE finds its line and matched raw, unstripped (Q10). It is timed
  only when it opens with the uppercase keyword at column 0, an in-range time
  and a `:` separator not followed by a digit (`TIMED`: "AT 9:01pm: ...",
  "AT 21:01: ...", "AT 9pm: ..."): the WHOLE prompt, `AT` line included, is
  written verbatim to `pending/<id>.json` and the session is told to hold it
  and arm the waker. A line that opens with `AT ` but is not timed (no
  separator, an out-of-range time, an hour from 1 to 12 with no am/pm, a bare
  hour, a spring-forward gap time), and a near-miss (`at <digit>` in any case
  or indentation, Q15), are held: the prompt is blocked with the reading this
  hook would use, or none, and the operator resends it in the `AT` form.
  Every other prompt is untimed, whatever times it mentions; no clock search
  runs anywhere else, and no injected envelope opens with `AT ` or
  `at <digit>`. A time
  in the current minute is due now: it is not stored and runs at once. A
  store that cannot be written holds the prompt rather than running it. Every non-held prompt, a completion notification
  included, then runs the backstop: each eligible entry that is due is
  claimed by `os.replace` into `fired/` and its stored text delivered, so
  exactly one delivery wins. Delivery is at most once: an entry claimed by a
  hook that then fails, or for a prompt a sibling hook blocks, is not
  redelivered (ruled residuals RR1, RR2).
  A first line `AT cancel <id>` (read before the timed form) is answered by
  the hook and blocked, never run: an eligible pending entry moves into
  `cancelled/` by the same single-winner `os.replace` that `fired/` uses, so
  nothing reading `pending/` (delivery, re-arm, dedupe) ever sees it again;
  otherwise the reply names the state that kept it from moving. Any other
  line opening with `at cancel` is held with the cancel resend text. An
  untimed operator prompt (not an injected envelope) carries, after the
  backstop, one note per eligible pending entry naming its id, its
  instruction without the `AT` line, and the `AT cancel <id>` line (AC8).
- `session` (SessionStart `startup|resume|clear|fork`). On every source it
  asks the session to re-arm the waker for each eligible entry that is not
  yet due. On `clear` the pre-clear sleep usually survives too, but it is
  never started when the storing turn ended first; a duplicate waker is
  harmless, because delivery is a single-winner claim. It never claims a due
  entry: the next prompt's backstop does, because a SessionStart injection
  does not start a turn, so an entry already due runs at the session's first
  turn after the start time (AC2; ruled residual RR11, handoff R1).

The waker is the repo's existing timed-work path (R-0376, R-0086): a
`run_in_background` Bash sleep until the entry's absolute start (the command
computes its own wait when it runs), whose description `start-gate fire <id>`
is the only place the completion notification carries the id.

Eligibility: non-interactive entrypoints (`claude -p`, SDK) never store,
deliver, cancel or re-arm; an AT-shaped first line there is held. An entry belongs to the session whose `claude` process (pid and
start time) stored it. Once that process is gone (a reused pid counts as
gone), or when the owner was unresolvable at store time, any interactive
session in the same project may deliver it (residual R3). The project is the
git toplevel of the hook's `cwd` (the nearest ancestor holding `.git`), else
that `cwd`, so a session that `cd`s into a subdirectory keeps its key. An entry with a
live, different owner is never touched.

The hook never states a clock reading in its own directives or messages
(AC5); only a held line's block reason names the reading AC3 requires.
Any other internal error exits 0: for a prompt whose first line is timed or
held in shape it blocks the prompt (fail closed), otherwise it prints
nothing. An entry already stored before the error stays pending and is
delivered at its time; a resend reuses it (dedupe).
"""
from __future__ import annotations

import json
import math
import os
import re
import secrets
import sys
from datetime import datetime, time, timedelta, timezone, tzinfo
from pathlib import Path

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE))
sys.path.insert(0, str(HERE.parent / "settings"))

import batch_provenance  # noqa: E402
import enforce_belt_arming  # noqa: E402

STORE_RELDIR = Path(".claude") / "state" / "start-gate"
#: The store `main` uses; a test points it elsewhere.
STORE = Path.home() / STORE_RELDIR

#: The one timed form (Q10). `AT` is case-sensitive, am/pm is not. The
#: `:(?!\d)` separator cannot be read as the `h:mm` colon, so "AT 9:01pm x"
#: never backtracks into a bare hour. The instruction (`rest`) may be empty
#: when it follows on a later line. A readable time with no separator matches
#: with `sep` None, so its hold can name the reading; a time with no am/pm
#: followed by a digit, `.` or `:` does not match at all (no reading). A
#: written am/pm is possessive and ends the time, whatever follows it, so the
#: hold never drops it and reads "9:01pm:5" as am (pass-2 survivor S1).
_TIMED_SOURCE = (r"^AT (?P<h>\d{1,2})(?::(?P<m>\d{2}))?\s*(?P<ap>(?i:[ap]m))?+"
                 r"(?:\s*(?P<sep>:)(?!\d)\s*(?P<rest>.*)|(?(ap)|(?![\d.:])).*)$")
TIMED = re.compile(_TIMED_SOURCE)
#: The same form read case-insensitively, only to name a near-miss's reading.
_TIMED_ANY_CASE = re.compile(_TIMED_SOURCE, re.I)
#: Zero-width characters `str.strip()` keeps: they count as blank, and as a
#: near-miss's indentation (pass-1 survivor S4).
_ZERO_WIDTH = "\u200b\u200c\u200d\u2060\ufeff"
#: A misplaced keyword is refused out loud (as `_FORCE_ANY_RE`), Q15: any
#: case or indentation, with or without a space before the digit (S3).
NEAR_MISS = re.compile(rf"^[\s{_ZERO_WIDTH}]*at\s*\d", re.I)
#: The cancel keyword (design amendment, operator decision 1 "a"): checked
#: before the timed form, on the same first line. `AT` is case-sensitive and
#: unindented; the id is read in any case and lowercased.
CANCEL = re.compile(r"^AT cancel (?P<id>[0-9a-fA-F]{8})\s*$")
#: Any other line opening with `at cancel` is held with the cancel resend
#: text, as Q15 holds a time near-miss.
CANCEL_NEAR_MISS = re.compile(rf"^[\s{_ZERO_WIDTH}]*at\s*cancel\b", re.I)
_CANCEL_RESEND = 'resend as "AT cancel <8-hex id>"'
_ENTRY_NAME = re.compile(r"^[0-9a-f]{8}\.json$")
_FIRE = re.compile(r'<summary>Background command "start-gate fire (?P<id>[0-9a-f]{8})"')
_NOTIFICATION = batch_provenance.INJECTED_ENVELOPES[0][1]


# --------------------------------------------------------------------------
# Grammar.

def _hour(h: int, ap: str | None) -> int | None:
    if ap:
        if not 1 <= h <= 12:
            return None
        return h % 12 + (12 if ap[0].lower() == "p" else 0)
    return h if 0 <= h <= 23 else None


def _read_time(match: re.Match[str]) -> tuple[tuple[int, int] | None, bool]:
    """(the in-range (hour, minute) a `TIMED` match reads, or None; whether
    it is unambiguous). Without am/pm the hour must be 0 or 13-23 and a
    minute must be written: an hour from 1 to 12, or a bare hour, is a
    reading but ambiguous (AC3)."""
    hour = _hour(int(match["h"]), match["ap"])
    minute = int(match["m"]) if match["m"] else 0
    if hour is None or not 0 <= minute <= 59:
        return None, False
    if match["ap"] is None and (match["m"] is None or 1 <= hour <= 12):
        return (hour, minute), False
    return (hour, minute), True


def first_nonblank_line(prompt: str) -> str:
    """The first non-blank line, raw (as FORCE/PARK/UI find theirs), or "".
    A line of whitespace and zero-width characters only is blank."""
    lines = prompt.split("\n")
    index = next((i for i, t in enumerate(lines)
                  if not re.fullmatch(rf"[\s{_ZERO_WIDTH}]*", t)), None)
    return "" if index is None else lines[index]


def classify(prompt: str) -> tuple[str, tuple[int, int] | None, str]:
    """("timed", (hour, minute), line) | ("held", reading or None, line) |
    ("cancel", None, line) | ("cancel-held", None, line) |
    ("untimed", None, ""). Only the first non-blank line is read, unstripped.
    Its instruction may follow on a later line; an `AT <time>:` with no
    instruction anywhere is held with its reading. A cancel line is read
    first: `AT cancel <id>`, or a near-miss of it, held."""
    line = first_nonblank_line(prompt)
    if CANCEL.match(line):
        return "cancel", None, line
    if CANCEL_NEAR_MISS.match(line):
        return "cancel-held", None, line
    if line.startswith("AT "):
        match = TIMED.match(line)
        if match is None:
            return "held", None, line
        hm, unambiguous = _read_time(match)
        has_body = match["sep"] is not None and bool(
            first_nonblank_line(match["rest"] + "\n" + prompt.partition(line)[2]))
        return ("timed" if unambiguous and has_body else "held"), hm, line
    if NEAR_MISS.match(line):
        match = _TIMED_ANY_CASE.match(line.lstrip())
        return "held", _read_time(match)[0] if match and match["sep"] else None, line
    return "untimed", None, ""


def show(hm: tuple[int, int]) -> str:
    hour, minute = hm
    return f"{(hour % 12) or 12}:{minute:02d} {'pm' if hour >= 12 else 'am'}"


def resolve(hm: tuple[int, int], now: datetime, zone) -> datetime | None:
    """The next start at wall time `hm` in `zone` from `now`'s minute on,
    DST-correct: the wall-clock date moves before localizing. The current
    minute counts as now, not as past, so its start may be up to 59 seconds
    before `now` (due at once). None when that wall time does not exist on the
    chosen date (a spring-forward gap), or occurs twice there with both still
    ahead (a fall-back overlap, ambiguous: AC3, pass-2 survivor S4). Every
    comparison is in UTC, so `fold` counts: a fall-back time whose fold=0 is
    already past takes fold=1 on the same date, before the next day."""
    local_now = now.astimezone(zone)
    local_today = local_now.date()
    this_minute = now.astimezone(timezone.utc).replace(second=0, microsecond=0)
    start = datetime.combine(local_today, time(*hm), tzinfo=zone)
    if start.astimezone(timezone.utc) < this_minute:
        start = start.replace(fold=1)
    if start.astimezone(timezone.utc) < this_minute:
        start = datetime.combine(local_today + timedelta(days=1), time(*hm), tzinfo=zone)
    round_trip = start.astimezone(timezone.utc).astimezone(zone)
    if round_trip.replace(tzinfo=None) != start.replace(tzinfo=None):
        return None
    if start.fold == 0 and start.utcoffset() != start.replace(fold=1).utcoffset():
        # fold=0 is at or after this minute, so the later fold=1 is too.
        return None
    return start


# --------------------------------------------------------------------------
# Store.

def _pending(store: Path) -> Path:
    return store / "pending"


def _fired(store: Path) -> Path:
    return store / "fired"


def _cancelled(store: Path) -> Path:
    return store / "cancelled"


def _read_entry(path: Path) -> dict | None:
    """The entry at `path`, or None when it is unreadable. A start with no
    UTC offset is unreadable: `_due` could not compare it with an aware now."""
    try:
        entry = json.loads(path.read_text(encoding="utf-8"))
        start = datetime.fromisoformat(entry["start"])
    except (OSError, ValueError, KeyError, TypeError, RecursionError):
        return None
    if start.tzinfo is None or start.utcoffset() is None:
        return None
    return entry if isinstance(entry, dict) and isinstance(entry.get("text"), str) else None


def pending_entries(store: Path) -> list[dict]:
    try:
        names = sorted(p.name for p in _pending(store).iterdir())
    except OSError:
        return []
    entries = []
    for name in names:
        if _ENTRY_NAME.match(name):
            entry = _read_entry(_pending(store) / name)
            if entry is not None and entry.get("id") == name[:-5]:
                entries.append(entry)
    return entries


def store_entry(store: Path, text: str, start: datetime, cwd: str,
                owner: tuple[int, float] | None, now: datetime,
                proc_root: str = "/proc") -> str:
    """Write the entry and return its id. The body goes to a temp file created
    O_EXCL under a name no other writer draws, then is published with
    `os.link`, which never replaces an existing entry: a concurrent writer
    that drew the same id loses the link and retries with a new id. A pending
    entry with the same text, start and project that this owner is
    `eligible` for is returned instead of a second one, so a resend stores
    nothing new (pass-2 survivor 2), a dead owner's entry is reused rather
    than run twice, and a live foreign owner's entry is left to it
    (post-verdict survivor 5). An unresolvable owner compares as
    (None, None)."""
    me = owner if owner is not None else (None, None)
    for entry in pending_entries(store):
        if ((entry["text"], entry["start"], entry.get("cwd")) == (text, start.isoformat(), cwd)
                and eligible(entry, me, cwd, proc_root)):
            return entry["id"]
    pending, fired = _pending(store), _fired(store)
    pending.mkdir(parents=True, exist_ok=True)
    fired.mkdir(parents=True, exist_ok=True)
    for _attempt in range(16):
        entry_id = secrets.token_hex(4)
        if ((fired / f"{entry_id}.json").exists()
                or (_cancelled(store) / f"{entry_id}.json").exists()):
            continue
        entry = {"id": entry_id, "text": text, "start": start.isoformat(), "cwd": cwd,
                 "owner_pid": owner[0] if owner else None,
                 "owner_start": owner[1] if owner else None,
                 "created": now.astimezone(timezone.utc).isoformat()}
        tmp = pending / f".tmp-{entry_id}-{secrets.token_hex(8)}"
        try:
            fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
            with os.fdopen(fd, "w", encoding="utf-8") as handle:
                handle.write(json.dumps(entry, sort_keys=True) + "\n")
            try:
                os.link(tmp, pending / f"{entry_id}.json")
            except FileExistsError:
                continue
            return entry_id
        finally:
            try:
                tmp.unlink(missing_ok=True)
            except OSError:
                # A failed cleanup is not a failed store: once linked, the
                # entry is stored (pass-1 survivor S8).
                pass
    raise OSError("start-gate: no free entry id")


def claim(store: Path, entry_id: str) -> bool:
    """Move the entry into `fired/`; True only for the one caller that won."""
    try:
        _fired(store).mkdir(parents=True, exist_ok=True)
        os.replace(_pending(store) / f"{entry_id}.json", _fired(store) / f"{entry_id}.json")
    except OSError:
        return False
    return True


def _settled_state(store: Path, entry_id: str) -> str:
    """Where an entry no longer pending went, for a cancel that moved nothing."""
    if (_fired(store) / f"{entry_id}.json").exists():
        return "already ran"
    if (_cancelled(store) / f"{entry_id}.json").exists():
        return "already cancelled"
    return "not found"


def cancel(store: Path, entry_id: str, owner, cwd: str, proc_root: str) -> str | None:
    """Withdraw a pending entry this owner is eligible for: None when it moved
    into `cancelled/`, else the state that kept it from moving. The move is
    `os.replace` on the same source `claim` renames, so a cancel racing a
    delivery has one winner; the loser's `FileNotFoundError` reports the
    winner's state."""
    path = _pending(store) / f"{entry_id}.json"
    entry = _read_entry(path) if path.exists() else None
    if entry is None or entry.get("id") != entry_id:
        return _settled_state(store, entry_id)
    if not eligible(entry, owner, cwd, proc_root):
        if (entry.get("owner_pid") is not None
                and _owner_alive(entry.get("owner_pid"), entry.get("owner_start"), proc_root)):
            return "owned by another live session"
        return "stored for another project"
    try:
        _cancelled(store).mkdir(parents=True, exist_ok=True)
        os.replace(path, _cancelled(store) / f"{entry_id}.json")
    except FileNotFoundError:
        return _settled_state(store, entry_id)
    return None


# --------------------------------------------------------------------------
# Eligibility.

def _owner_alive(pid: object, start: object, proc_root: str) -> bool:
    if not isinstance(pid, int) or isinstance(pid, bool):
        return False
    if enforce_belt_arming._comm(proc_root, pid) != "claude":
        return False
    return enforce_belt_arming._process_start(proc_root, pid) == start


def eligible(entry: dict, owner: tuple[int, float] | None, cwd: str, proc_root: str) -> bool:
    entry_pid, entry_start = entry.get("owner_pid"), entry.get("owner_start")
    if owner is not None and (entry_pid, entry_start) == tuple(owner):
        return True
    if entry_pid is None or not _owner_alive(entry_pid, entry_start, proc_root):
        return entry.get("cwd") == cwd
    return False


def project_root(cwd: str) -> str:
    """The git toplevel of `cwd` (its nearest ancestor holding a `.git` entry,
    a worktree's `.git` file included), else `cwd` itself. Entries are keyed
    on it, so a session that has `cd`ed into a subdirectory keeps its key."""
    real = Path(os.path.realpath(cwd))
    for candidate in (real, *real.parents):
        if (candidate / ".git").exists():
            return str(candidate)
    return str(real)


def _due(entry: dict, now: datetime) -> bool:
    return datetime.fromisoformat(entry["start"]) <= now


# --------------------------------------------------------------------------
# The text the hook emits. None of it states a clock reading (AC5).

def waker(entry_id: str, start: datetime) -> str:
    """The re-arm directive. The command derives its wait from the absolute
    start when it runs, so a delay before the session launches it does not
    delay delivery."""
    epoch = math.ceil(start.timestamp())
    return ("Run Bash with run_in_background: true, description exactly "
            f"`start-gate fire {entry_id}` (the description is load-bearing: it is the only "
            "place the completion notification carries the id), command "
            f"`n=$(( {epoch} - $(date +%s) )); [ \"$n\" -gt 0 ] && sleep \"$n\"; "
            f"echo \"start-gate fire {entry_id}\"`. Do not wait on it or "
            "poll it. Never state the current time, the start time or the wait.")


def delivery(entry: dict) -> str:
    return (f"Timed instruction {entry['id']} is running from the store now. Say so in one "
            "line, then run it as the operator's message:\n\n" + entry["text"])


def instruction(text: str) -> str:
    """The stored text without its `AT <time>:` line, on one line, cut to 60
    characters, so the pending note names no clock reading (AC5). A clock
    token in the instruction itself is redacted before the cut (AC8, operator
    Q3, pass-2 survivor S9); a miss here is cosmetic, never a run-early."""
    line = first_nonblank_line(text)
    match = TIMED.match(line)
    rest = match["rest"] if match is not None and match["sep"] is not None else ""
    body = " ".join((rest + "\n" + text.partition(line)[2]).split())
    body = re.sub(r"\d{1,2}(?::\d{2})+(?:\s*[ap]\.?m\b\.?)?|\d{1,2}\s*[ap]\.?m\b\.?",
                  "<time>", body, flags=re.I)
    return body if len(body) <= 60 else body[:57] + "..."


def pending_note(entry: dict) -> str:
    return (f"Pending timed instruction {entry['id']}: \"{instruction(entry['text'])}\". If the "
            "operator's message withdraws it, give them the line: "
            f"AT cancel {entry['id']}")


def cancel_reply(prompt: str, line: str, entry_id: str, state: str | None) -> str:
    reason = (f"start-gate: cancelled {entry_id}; it will not run." if state is None else
              f"start-gate: no pending entry {entry_id} for this session: {state}.")
    if first_nonblank_line(prompt.partition(line)[2]):
        reason += " The rest of this message did not run; resend it."
    return reason


def _deliver_due(store: Path, now: datetime, owner, cwd: str, proc_root: str) -> list[str]:
    out = []
    for entry in pending_entries(store):
        if _due(entry, now) and eligible(entry, owner, cwd, proc_root) and claim(store, entry["id"]):
            out.append(delivery(entry))
    return out


def handle_prompt(payload: dict, *, now: datetime, zone, store: Path,
                  owner: tuple[int, float] | None, entrypoint: str | None,
                  proc_root: str = "/proc") -> dict | None:
    """The hook's JSON output for one UserPromptSubmit, or None for no output.
    `zone` is None when the operator's zone could not be read. Under a
    non-interactive entrypoint nothing is stored, delivered or cancelled, and
    an AT-shaped first line is held rather than run now (pass-2 survivor S3)."""
    prompt = payload.get("prompt")
    if not isinstance(prompt, str):
        return None
    if entrypoint is not None:
        if classify(prompt)[0] == "untimed":
            return None
        return {"decision": "block",
                "reason": ("start-gate: held, not run. Timed messages are not accepted in a "
                           "non-interactive session; nothing was stored or cancelled. Resend "
                           "it without a leading `AT`/`at <digit>` to run it now.")}
    cwd = project_root(payload.get("cwd") or os.getcwd())
    contexts: list[str] = []
    system: str | None = None

    # a. A waker's completion notification.
    envelope = batch_provenance.injected_envelope(prompt)
    # Fired ids whose entry is due: the backstop below delivers them, or, when
    # a cancel or another session moves them first, reports where they went.
    fired_due: list[str] = []
    # Settled-state lines, by index into `contexts`, and the ending each takes
    # when nothing is delivered beside it: "reply with nothing" would
    # contradict a delivery in the same context (post-verdict PV3).
    settled: list[tuple[int, str]] = []
    if envelope == _NOTIFICATION:
        for entry_id in dict.fromkeys(m["id"] for m in _FIRE.finditer(prompt)):
            path = _pending(store) / f"{entry_id}.json"
            entry = _read_entry(path) if path.exists() else None
            if entry is None and (_cancelled(store) / f"{entry_id}.json").exists():
                settled.append((len(contexts), "; reply with nothing."))
                contexts.append(f"start-gate: {entry_id} was cancelled")
            elif entry is None:
                settled.append((len(contexts), "; reply with nothing."))
                contexts.append(f"start-gate: {entry_id} already delivered")
            elif eligible(entry, owner, cwd, proc_root) and not _due(entry, now):
                settled.append((len(contexts), " Then reply with nothing."))
                contexts.append(waker(entry_id, datetime.fromisoformat(entry["start"])))
            elif _due(entry, now):
                fired_due.append(entry_id)

    kind, hm, line = classify(prompt)
    # b. A cancel line is answered by the hook, never run as a message (AC7).
    if kind == "cancel":
        entry_id = CANCEL.match(line)["id"].lower()
        state = cancel(store, entry_id, owner, cwd, proc_root)
        return {"decision": "block", "reason": cancel_reply(prompt, line, entry_id, state)}
    if kind == "cancel-held":
        quoted = line.strip() if len(line.strip()) <= 120 else line.strip()[:117] + "..."
        return {"decision": "block",
                "reason": ("start-gate: held, not run. The first line opens like a cancel but "
                           f"is not the cancel form: '{quoted}'; nothing was cancelled and "
                           f"none of it ran: {_CANCEL_RESEND} (uppercase `AT` at the start of "
                           "the first line, then `cancel` and the entry's 8-hex id, nothing "
                           "else on the line).")}
    reading = None
    if kind == "timed":
        if zone is None:
            kind, reading = "held", "none (zone unreadable)"
        else:
            start = resolve(hm, now, zone)
            if start is None:
                kind = "held"
            elif start <= now:
                # The named minute is the current one: due now, nothing to store.
                kind = "now"
                contexts.append("This message names the current minute as its start, so it "
                                "runs now. Say so in one line, then run it.")
    if kind == "timed":
        # A resend of an entry that is already due stores nothing new: the
        # backstop on this prompt delivers that entry (pass-2 survivor S5).
        # The context naming it waits on the backstop's claim (post-verdict
        # PV2): it promises a delivery only when one is made.
        resent = next((entry["id"] for entry in pending_entries(store)
                       if entry["text"] == prompt and entry.get("cwd") == cwd
                       and _due(entry, now) and eligible(entry, owner, cwd, proc_root)), None)
        if resent is not None:
            kind = "resent"
            resent_at = len(contexts)
            fired_due.append(resent)
    if kind == "timed":
        try:
            entry_id = store_entry(store, prompt, start, cwd, owner, now, proc_root)
        except Exception:  # noqa: BLE001 - an unwritable store holds, never runs
            kind, reading = "held", f"{show(hm)} (the store could not be written)"
    if kind == "held":
        if reading is None:
            reading = show(hm) if hm is not None else "none"
        quoted = line.strip() if len(line.strip()) <= 120 else line.strip()[:117] + "..."
        return {"decision": "block",
                "reason": ("start-gate: held, not run. The first line opens like a start time "
                           f"but is not the timed form: '{quoted}'. Reading I would use: "
                           f"{reading}. Resend as `AT 9:01pm: …` (uppercase `AT` at the start "
                           "of the first line, the time, then `:`), or without a leading "
                           "`AT`/`at <digit>` to run it now.")}
    if kind == "timed":
        system = f"start-gate: timed instruction stored as {entry_id}."
        contexts.append(f"This message is a timed instruction stored as {entry_id}. "
                        "Do not act on any of it now. " + waker(entry_id, start)
                        + f" Then reply with exactly: `Timed — stored as {entry_id}.`")

    # e. The backstop, on every non-held prompt.
    delivered = _deliver_due(store, now, owner, cwd, proc_root)
    if kind == "resent":
        made = any(text.startswith(f"Timed instruction {resent} ") for text in delivered)
        contexts.insert(resent_at, (f"This message repeats timed instruction {resent}, which is "
                                    "due, so nothing new is stored. "
                                    + ("It runs once, from the store, as delivered below; do not "
                                       "run this message on its own." if made else
                                       "Do not run this message.")))
    contexts.extend(delivered)
    for index, ending in settled:
        contexts[index] += ("." if ending.startswith(";") else "") if delivered else ending
    # A fired id this backstop did not deliver and that is no longer pending
    # lost to a cancel or another delivery: report the winner's state (AC7,
    # pass-2 survivor S8).
    for entry_id in fired_due:
        if (not any(text.startswith(f"Timed instruction {entry_id} ") for text in delivered)
                and not (_pending(store) / f"{entry_id}.json").exists()):
            contexts.append(f"start-gate: {entry_id} {_settled_state(store, entry_id)}"
                            + ("." if delivered else "; reply with nothing."))
    # f. The pending note (AC8): after the backstop, so an entry delivered on
    # this prompt is not also listed; never on an injected envelope.
    if kind == "untimed" and envelope is None:
        contexts.extend(pending_note(entry) for entry in pending_entries(store)
                        if eligible(entry, owner, cwd, proc_root))
    if not contexts and system is None:
        return None
    out: dict = {"hookSpecificOutput": {"hookEventName": "UserPromptSubmit",
                                        "additionalContext": "\n\n".join(contexts)}}
    if system is not None:
        out["systemMessage"] = system
    return out


def handle_session(payload: dict, *, now: datetime, store: Path,
                   owner: tuple[int, float] | None, entrypoint: str | None,
                   proc_root: str = "/proc") -> dict | None:
    """Re-arm the waker for each eligible entry not yet due, on every source,
    `clear` included; never claims."""
    if entrypoint is not None:
        return None
    cwd = project_root(payload.get("cwd") or os.getcwd())
    directives = [waker(entry["id"], datetime.fromisoformat(entry["start"]))
                  for entry in pending_entries(store)
                  if not _due(entry, now) and eligible(entry, owner, cwd, proc_root)]
    if not directives:
        return None
    return {"hookSpecificOutput": {"hookEventName": "SessionStart",
                                   "additionalContext": "start-gate: timed instructions are "
                                   "stored for this session. Re-arm each one: "
                                   + "\n\n".join(directives)}}


# --------------------------------------------------------------------------
# I/O.

def _test_targets_real_store(store: Path) -> bool:
    """A test process never writes the operator's real store (as
    `prompt_marker.py`'s guard, harmonic-forge#1555)."""
    under_test = "unittest" in sys.modules or os.environ.get("HARMONIC_FORGE_TESTING") == "1"
    if not under_test:
        return False
    try:
        return store.resolve() == (Path.home() / STORE_RELDIR).resolve()
    except OSError:
        return True


def current_owner(proc_root: str = "/proc") -> tuple[int, float] | None:
    pid = enforce_belt_arming.owner_claude_pid(proc_root)
    if pid is None:
        return None
    started = enforce_belt_arming._process_start(proc_root, pid)
    return None if started is None else (pid, started)


def _zone() -> tzinfo | None:
    import instance  # noqa: PLC0415
    try:
        zone, _defaulted = instance.timezone()
    except (ValueError, KeyError):
        # KeyError covers ZoneInfoNotFoundError for the default zone with no
        # tz database (pass-1 survivor S5): held as an unreadable zone.
        return None
    return zone


#: The entry mode comes from the payload's event name, not an argument: the
#: lane hook set accepts only the two argument-free command templates
#: (`tools/lane/hookset_root.py` TEMPLATES).
MODES = {"UserPromptSubmit": "prompt", "SessionStart": "session"}


def main() -> int:
    payload, mode = None, None
    try:
        payload = json.loads(sys.stdin.read() or "{}")
        mode = MODES.get(payload.get("hook_event_name")) if isinstance(payload, dict) else None
        if mode is None:
            return 0
        store = STORE
        if _test_targets_real_store(store):
            return 0
        now = datetime.now(timezone.utc)
        entrypoint = batch_provenance.non_interactive_entrypoint()
        # A non-interactive prompt still reaches `handle_prompt`, which holds
        # an AT-shaped line instead of letting it run now (pass-2 survivor S3).
        if entrypoint is not None and mode == "session":
            return 0
        if mode == "prompt":
            out = handle_prompt(payload, now=now, zone=_zone(), store=store,
                                owner=current_owner(), entrypoint=entrypoint)
        else:
            out = handle_session(payload, now=now, store=store,
                                 owner=current_owner(), entrypoint=entrypoint)
        if out:
            print(json.dumps(out))
    except Exception:  # noqa: BLE001 - fail closed for an AT prompt, else print nothing
        # An error on a prompt whose first line is timed or held in shape
        # holds it: printing nothing would run it now (pass-1 survivors S5, S6).
        prompt = payload.get("prompt") if mode == "prompt" else None
        kind = classify(prompt)[0] if isinstance(prompt, str) else "untimed"
        if kind in ("cancel", "cancel-held"):
            match = CANCEL.match(first_nonblank_line(prompt))
            entry_id = match["id"].lower() if match else "<8-hex id>"
            print(json.dumps({"decision": "block",
                              "reason": ("start-gate: cancel not applied; resend "
                                         f"\"AT cancel {entry_id}\".")}))
        elif kind != "untimed":
            print(json.dumps({"decision": "block",
                              "reason": ("start-gate: held, not run now. The hook could not "
                                         "process this message, so none of it runs now; "
                                         "resend it as `AT 9:01pm: …`.")}))
        return 0
    return 0


if __name__ == "__main__":
    sys.exit(main())
