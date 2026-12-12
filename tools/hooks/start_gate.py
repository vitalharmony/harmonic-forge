#!/usr/bin/env python3
"""The start gate: a message that opens with a start time is stored durably
and run at that time, surviving `/clear` (harmonic-forge#1835).

Root cause (issue body, Problem): "a `/clear` or restart before the start
time loses the instruction, since nothing durable holds it". Prose rule
R-0446 asked the session itself to be the store; harmonic-forge#1766's
sticky-wicket verdict deferred it here. The model is POSIX at(1): the job is
stored, then run in a separate invocation, so it outlives the submitter.

Two entry modes, chosen by the payload's `hook_event_name`:

- `prompt` (UserPromptSubmit). The first line only, stripped and
  case-insensitive, is read against a narrow grammar. A STRICT, in-range
  time ("at 9:01 pm, ...", "21:01 ...", "9pm ...") is timed: the WHOLE
  prompt is written verbatim to `pending/<id>.json` and the session is told
  to hold it and arm the waker. A line that only looks like a time (LOOSE)
  is held: the prompt is blocked with the reading this hook would use. A `.`
  separator is never a time on its own, so "0.5 milestone: ..." and "2.1.248
  is out" are untimed. Every non-held prompt, a completion notification
  included, then runs the backstop: each eligible entry that is due is
  claimed by `os.replace` into `fired/` and its stored text delivered, so
  exactly one delivery wins.
- `session` (SessionStart `startup|resume|clear|fork`). On `clear` it does
  nothing: the pre-clear background sleep survives the clear in the same
  `claude` process. On the other sources it asks the session to re-arm the
  waker for each eligible entry that is not yet due. It never claims a due
  entry: the next prompt's backstop does, because a SessionStart injection
  does not start a turn (residual R1).

The waker is the repo's existing timed-work path (R-0376, R-0086): a
`run_in_background` Bash `sleep N`, whose description `start-gate fire <id>`
is the only place the completion notification carries the id.

Eligibility: non-interactive entrypoints (`claude -p`, SDK) are skipped
entirely. An entry belongs to the session whose `claude` process (pid and
start time) stored it. Once that process is gone (a reused pid counts as
gone), or when the owner was unresolvable at store time, any interactive
session in the same `cwd` may deliver it (residual R3). An entry with a
live, different owner is never touched.

The hook never states a clock reading in its own directives or messages
(AC5); only a held line's block reason names the reading AC3 requires.
Any internal error prints nothing, exits 0 and writes nothing partial.
"""
from __future__ import annotations

import json
import math
import os
import re
import secrets
import sys
from datetime import datetime, time, timedelta, timezone
from pathlib import Path

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE))
sys.path.insert(0, str(HERE.parent / "settings"))

import batch_provenance  # noqa: E402
import enforce_belt_arming  # noqa: E402

STORE_RELDIR = Path(".claude") / "state" / "start-gate"
#: The store `main` uses; a test points it elsewhere.
STORE = Path.home() / STORE_RELDIR

_AP = r"(?P<ap>[ap]\.?m\.?)"
_END = r"(?=[\s,;:]|$)"
STRICT = (
    re.compile(r"^(?:at\s+)?(?P<h>\d{1,2}):(?P<m>\d{2})\s*" + _AP + r"?" + _END, re.I),
    re.compile(r"^(?:at\s+)?(?P<h>\d{1,2})\s*" + _AP + _END, re.I),
)
LOOSE = (
    re.compile(r"^(?:at\s+)?\d{1,3}\s*:\s*\d+", re.I),
    re.compile(r"^at\s+\d{1,3}\s*\.\s*\d+", re.I),
    re.compile(r"^\d{1,3}\s*\.\s*\d+\s*[ap]\.?\s*m\b", re.I),
    re.compile(r"^(?:at\s+)?\d{1,2}\s*[ap]\.?\s*m\b", re.I),
)
_READING = re.compile(r"(?P<h>\d{1,3})(?:\s*[:.]\s*(?P<m>\d+))?\s*(?P<ap>[ap])?", re.I)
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


def classify(first_line: str) -> tuple[str, tuple[int, int] | None, str]:
    """("timed", (hour, minute), token) | ("held", reading or None, token) |
    ("untimed", None, "")."""
    line = first_line.strip()
    for pattern in STRICT:
        match = pattern.match(line)
        if match:
            hour = _hour(int(match["h"]), match["ap"])
            minute = int(match.groupdict().get("m") or 0)
            if hour is not None and 0 <= minute <= 59:
                return "timed", (hour, minute), match.group(0)
            return "held", None, match.group(0)
    for pattern in LOOSE:
        match = pattern.match(line)
        if match:
            return "held", _reading(line), match.group(0)
    return "untimed", None, ""


def _reading(line: str) -> tuple[int, int] | None:
    """The in-range (hour, minute) a held line most plausibly opens with, else None."""
    body = re.sub(r"^at\s+", "", line, flags=re.I)
    match = _READING.match(body)
    if not match:
        return None
    hour = _hour(int(match["h"]), match["ap"])
    minute = int(match["m"]) if match["m"] else 0
    if hour is None or not 0 <= minute <= 59:
        return None
    return hour, minute


def show(hm: tuple[int, int]) -> str:
    hour, minute = hm
    return f"{(hour % 12) or 12}:{minute:02d} {'pm' if hour >= 12 else 'am'}"


def resolve(hm: tuple[int, int], now: datetime, zone) -> datetime | None:
    """The next start at wall time `hm` in `zone` after `now`, DST-correct:
    the wall-clock date moves before localizing. None when that wall time
    does not exist on the chosen date (a spring-forward gap). An ambiguous
    fall-back time takes fold=0."""
    local_today = now.astimezone(zone).date()
    start = datetime.combine(local_today, time(*hm), tzinfo=zone)
    if not start > now:
        start = datetime.combine(local_today + timedelta(days=1), time(*hm), tzinfo=zone)
    round_trip = start.astimezone(timezone.utc).astimezone(zone)
    if round_trip.replace(tzinfo=None) != start.replace(tzinfo=None):
        return None
    return start


def remaining(start: datetime, now: datetime) -> int:
    return max(0, math.ceil((start - now).total_seconds()))


# --------------------------------------------------------------------------
# Store.

def _pending(store: Path) -> Path:
    return store / "pending"


def _fired(store: Path) -> Path:
    return store / "fired"


def _read_entry(path: Path) -> dict | None:
    try:
        entry = json.loads(path.read_text(encoding="utf-8"))
        datetime.fromisoformat(entry["start"])
    except (OSError, ValueError, KeyError, TypeError):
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
                owner: tuple[int, float] | None, now: datetime) -> str:
    pending, fired = _pending(store), _fired(store)
    pending.mkdir(parents=True, exist_ok=True)
    fired.mkdir(parents=True, exist_ok=True)
    while True:
        entry_id = secrets.token_hex(4)
        if not (pending / f"{entry_id}.json").exists() and not (fired / f"{entry_id}.json").exists():
            break
    entry = {"id": entry_id, "text": text, "start": start.isoformat(), "cwd": cwd,
             "owner_pid": owner[0] if owner else None,
             "owner_start": owner[1] if owner else None,
             "created": now.astimezone(timezone.utc).isoformat()}
    tmp = pending / f".tmp-{entry_id}"
    try:
        tmp.write_text(json.dumps(entry, sort_keys=True) + "\n", encoding="utf-8")
        os.replace(tmp, pending / f"{entry_id}.json")
    except BaseException:
        tmp.unlink(missing_ok=True)
        raise
    return entry_id


def claim(store: Path, entry_id: str) -> bool:
    """Move the entry into `fired/`; True only for the one caller that won."""
    try:
        _fired(store).mkdir(parents=True, exist_ok=True)
        os.replace(_pending(store) / f"{entry_id}.json", _fired(store) / f"{entry_id}.json")
    except OSError:
        return False
    return True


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


def _due(entry: dict, now: datetime) -> bool:
    return datetime.fromisoformat(entry["start"]) <= now


# --------------------------------------------------------------------------
# The text the hook emits. None of it states a clock reading (AC5).

def waker(entry_id: str, seconds: int) -> str:
    return ("Run Bash with run_in_background: true, description exactly "
            f"`start-gate fire {entry_id}` (the description is load-bearing: it is the only "
            "place the completion notification carries the id), command "
            f"`sleep {seconds}; echo \"start-gate fire {entry_id}\"`. Do not wait on it or "
            "poll it. Never state the current time, the start time or the wait.")


def delivery(entry: dict) -> str:
    return (f"Timed instruction {entry['id']} is running from the store now. Say so in one "
            "line, then run it as the operator's message:\n\n" + entry["text"])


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
    `zone` is None when the operator's zone could not be read."""
    if entrypoint is not None:
        return None
    prompt = payload.get("prompt")
    if not isinstance(prompt, str):
        return None
    cwd = os.path.realpath(payload.get("cwd") or os.getcwd())
    contexts: list[str] = []
    system: str | None = None

    # a. A waker's completion notification.
    if batch_provenance.injected_envelope(prompt) == _NOTIFICATION:
        for entry_id in dict.fromkeys(m["id"] for m in _FIRE.finditer(prompt)):
            path = _pending(store) / f"{entry_id}.json"
            entry = _read_entry(path) if path.exists() else None
            if entry is None:
                contexts.append(f"start-gate: {entry_id} already delivered; reply with nothing.")
            elif eligible(entry, owner, cwd, proc_root) and not _due(entry, now):
                contexts.append(waker(entry_id, remaining(datetime.fromisoformat(entry["start"]), now))
                                + " Then reply with nothing.")

    first_line = prompt.split("\n", 1)[0]
    kind, hm, token = classify(first_line)
    reading = None
    if kind == "timed":
        if zone is None:
            kind, reading = "held", "none (zone unreadable)"
        else:
            start = resolve(hm, now, zone)
            if start is None:
                kind = "held"
    if kind == "held":
        if reading is None:
            reading = show(hm) if hm is not None else "none"
        return {"decision": "block",
                "reason": ("start-gate: held, not run. The first line begins like a time but "
                           f"does not resolve: '{token.strip()}'. Reading I would use: {reading}. "
                           "Resend with a time like 9:01 pm, or without a leading time.")}
    if kind == "timed":
        entry_id = store_entry(store, prompt, start, cwd, owner, now)
        system = f"start-gate: timed instruction stored as {entry_id}."
        contexts.append(f"This message is a timed instruction stored as {entry_id}. "
                        "Do not act on any of it now. " + waker(entry_id, remaining(start, now))
                        + f" Then reply with exactly: `Timed — stored as {entry_id}.`")

    # e. The backstop, on every non-held prompt.
    contexts.extend(_deliver_due(store, now, owner, cwd, proc_root))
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
    """Re-arm the waker for each eligible entry not yet due; never claims."""
    if entrypoint is not None or payload.get("source") == "clear":
        return None
    cwd = os.path.realpath(payload.get("cwd") or os.getcwd())
    directives = [waker(entry["id"], remaining(datetime.fromisoformat(entry["start"]), now))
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


def _zone():
    import instance  # noqa: PLC0415
    try:
        zone, _defaulted = instance.timezone()
    except ValueError:
        return None
    return zone


#: The entry mode comes from the payload's event name, not an argument: the
#: lane hook set accepts only the two argument-free command templates
#: (`tools/lane/hookset_root.py` TEMPLATES).
MODES = {"UserPromptSubmit": "prompt", "SessionStart": "session"}


def main() -> int:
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
        if entrypoint is not None:
            return 0
        if mode == "prompt":
            out = handle_prompt(payload, now=now, zone=_zone(), store=store,
                                owner=current_owner(), entrypoint=entrypoint)
        else:
            out = handle_session(payload, now=now, store=store,
                                 owner=current_owner(), entrypoint=entrypoint)
        if out:
            print(json.dumps(out))
    except Exception:  # noqa: BLE001 - print nothing, exit 0
        return 0
    return 0


if __name__ == "__main__":
    sys.exit(main())
