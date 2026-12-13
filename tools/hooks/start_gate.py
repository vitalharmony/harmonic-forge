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
  case-insensitive, is read against a narrow grammar, after any leading
  markers (`EOQ`, `NOW`, `y,`, `n,`, an issue key such as `F1835`, `Lane 2:`)
  are set aside, so a time after a marker is still timed (AC4). A STRICT,
  in-range, unambiguous time ("at 9:01 pm, ...", "21:01 ...", "9pm ...") is
  timed: the WHOLE prompt is written verbatim to `pending/<id>.json` and the
  session is told to hold it and arm the waker. A line that only looks like a
  time (LOOSE), a clock time with no am/pm and an hour from 1 to 12 ("at
  9:01"), and a bare hour after `at` ("at 9") are held: the prompt is blocked
  with the reading this hook would use. A `.` separator is never a time on
  its own, so "0.5 milestone: ..." and "2.1.248 is out" are untimed. A time
  in the current minute is due now: it is not stored and runs at once. A
  store that cannot be written holds the prompt rather than running it. Every non-held prompt, a completion notification
  included, then runs the backstop: each eligible entry that is due is
  claimed by `os.replace` into `fired/` and its stored text delivered, so
  exactly one delivery wins. A `delivered/<id>` marker is written only after
  the output is printed; a fired entry left unmarked past RECLAIM_AFTER (its
  claimer failed before delivery) is moved back to `pending/` by the next
  prompt or SessionStart, so it is delivered once rather than lost.
- `session` (SessionStart `startup|resume|clear|fork`). On every source it
  asks the session to re-arm the waker for each eligible entry that is not
  yet due. On `clear` the pre-clear sleep usually survives too, but it is
  never started when the storing turn ended first; a duplicate waker is
  harmless, because delivery is a single-winner claim. It never claims a due
  entry: the next prompt's backstop does, because a SessionStart injection
  does not start a turn (residual R1).

The waker is the repo's existing timed-work path (R-0376, R-0086): a
`run_in_background` Bash sleep until the entry's absolute start (the command
computes its own wait when it runs), whose description `start-gate fire <id>`
is the only place the completion notification carries the id.

Eligibility: non-interactive entrypoints (`claude -p`, SDK) are skipped
entirely. An entry belongs to the session whose `claude` process (pid and
start time) stored it. Once that process is gone (a reused pid counts as
gone), or when the owner was unresolvable at store time, any interactive
session in the same project may deliver it (residual R3). The project is the
git toplevel of the hook's `cwd` (the nearest ancestor holding `.git`), else
that `cwd`, so a session that `cd`s into a subdirectory keeps its key. An entry with a
live, different owner is never touched.

The hook never states a clock reading in its own directives or messages
(AC5); only a held line's block reason names the reading AC3 requires.
Any other internal error prints nothing, exits 0 and writes nothing partial.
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
    re.compile(r"^at\s+\d{1,2}" + _END, re.I),
    re.compile(r"^(?:at\s+)?\d{1,3}\s*:\s*\d+", re.I),
    re.compile(r"^at\s+\d{1,3}\s*\.\s*\d+", re.I),
    re.compile(r"^\d{1,3}\s*\.\s*\d+\s*[ap]\.?\s*m\b", re.I),
    re.compile(r"^(?:at\s+)?\d{1,2}\s*[ap]\.?\s*m\b", re.I),
)
_READING = re.compile(r"(?P<h>\d{1,3})(?:\s*[:.]\s*(?P<m>\d+))?\s*(?P<ap>[ap])?", re.I)
#: A leading marker that is set aside before the time is read (AC4): an EOQ or
#: NOW directive, a y/n answer, a repo-prefixed issue key, or a lane address.
_MARKER = re.compile(r"^(?:(?:EOQ|NOW)\b[,:]?|(?:y|n|yes|no)\s*,|[HFIOKYDP]\d+\b[,:]?"
                     r"|lane\s*\d\s*:)\s*", re.I)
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
    while (marker := _MARKER.match(line)) and marker.end():
        line = line[marker.end():]
    for pattern in STRICT:
        match = pattern.match(line)
        if match:
            hour = _hour(int(match["h"]), match["ap"])
            minute = int(match.groupdict().get("m") or 0)
            if hour is not None and 0 <= minute <= 59:
                if match["ap"] is None and 1 <= hour <= 12:
                    # No am/pm and an hour that reads either way: held (AC3).
                    return "held", (hour, minute), match.group(0)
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
    """The next start at wall time `hm` in `zone` from `now`'s minute on,
    DST-correct: the wall-clock date moves before localizing. The current
    minute counts as now, not as past, so its start may be up to 59 seconds
    before `now` (due at once). None when that wall time does not exist on the
    chosen date (a spring-forward gap). An ambiguous fall-back time takes
    fold=0."""
    local_now = now.astimezone(zone)
    local_today = local_now.date()
    this_minute = local_now.replace(second=0, microsecond=0)
    start = datetime.combine(local_today, time(*hm), tzinfo=zone)
    if start < this_minute:
        start = datetime.combine(local_today + timedelta(days=1), time(*hm), tzinfo=zone)
    round_trip = start.astimezone(timezone.utc).astimezone(zone)
    if round_trip.replace(tzinfo=None) != start.replace(tzinfo=None):
        return None
    return start


# --------------------------------------------------------------------------
# Store.

def _pending(store: Path) -> Path:
    return store / "pending"


def _fired(store: Path) -> Path:
    return store / "fired"


def _read_entry(path: Path) -> dict | None:
    """The entry at `path`, or None when it is unreadable. A start with no
    UTC offset is unreadable: `_due` could not compare it with an aware now."""
    try:
        entry = json.loads(path.read_text(encoding="utf-8"))
        start = datetime.fromisoformat(entry["start"])
    except (OSError, ValueError, KeyError, TypeError):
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
                owner: tuple[int, float] | None, now: datetime) -> str:
    """Write the entry and return its id. The body goes to a temp file created
    O_EXCL under a name no other writer draws, then is published with
    `os.link`, which never replaces an existing entry: a concurrent writer
    that drew the same id loses the link and retries with a new id."""
    pending, fired = _pending(store), _fired(store)
    pending.mkdir(parents=True, exist_ok=True)
    fired.mkdir(parents=True, exist_ok=True)
    for _attempt in range(16):
        entry_id = secrets.token_hex(4)
        if (fired / f"{entry_id}.json").exists():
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
            tmp.unlink(missing_ok=True)
    raise OSError("start-gate: no free entry id")


def _delivered(store: Path) -> Path:
    return store / "delivered"


#: How long a claimed entry may wait for its delivered marker before it is
#: taken as lost and returned to `pending/`. The claiming hook prints within
#: milliseconds; the margin keeps a slow claimer from being re-armed under it.
RECLAIM_AFTER = timedelta(seconds=120)


def claim(store: Path, entry_id: str, now: datetime | None = None) -> bool:
    """Move the entry into `fired/`; True only for the one caller that won.
    The entry's mtime is set to the claim time first (rename keeps it), so
    `rearm_undelivered` can tell an in-flight claim from a lost one."""
    stamp = (now or datetime.now(timezone.utc)).timestamp()
    source = _pending(store) / f"{entry_id}.json"
    try:
        _fired(store).mkdir(parents=True, exist_ok=True)
        os.utime(source, (stamp, stamp))
        os.replace(source, _fired(store) / f"{entry_id}.json")
    except OSError:
        return False
    return True


def mark_delivered(store: Path, entry_ids: list[str]) -> None:
    """Record that each claimed entry's delivery was printed (survivor 11).
    Called only after the hook's output is written and flushed."""
    if not entry_ids:
        return
    _delivered(store).mkdir(parents=True, exist_ok=True)
    for entry_id in entry_ids:
        (_delivered(store) / entry_id).touch()


def rearm_undelivered(store: Path, now: datetime) -> list[str]:
    """Return to `pending/` each fired entry with no delivered marker whose
    claim is older than RECLAIM_AFTER: its claimer failed before printing, so
    the instruction would otherwise be lost (survivor 11, AC1). `os.replace`
    back is the single-winner move, so racing sessions re-arm it once, and the
    normal claim then delivers it once."""
    try:
        names = sorted(p.name for p in _fired(store).iterdir())
    except OSError:
        return []
    rearmed = []
    for name in names:
        if not _ENTRY_NAME.match(name) or (_delivered(store) / name[:-5]).exists():
            continue
        path = _fired(store) / name
        try:
            claimed = datetime.fromtimestamp(path.stat().st_mtime, timezone.utc)
            if now - claimed < RECLAIM_AFTER:
                continue
            _pending(store).mkdir(parents=True, exist_ok=True)
            os.replace(path, _pending(store) / name)
        except OSError:
            continue
        rearmed.append(name[:-5])
    return rearmed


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


def _deliver_due(store: Path, now: datetime, owner, cwd: str, proc_root: str,
                 claimed: list[str] | None) -> list[str]:
    out = []
    for entry in pending_entries(store):
        if (_due(entry, now) and eligible(entry, owner, cwd, proc_root)
                and claim(store, entry["id"], now)):
            out.append(delivery(entry))
            if claimed is not None:
                claimed.append(entry["id"])
    return out


def handle_prompt(payload: dict, *, now: datetime, zone, store: Path,
                  owner: tuple[int, float] | None, entrypoint: str | None,
                  proc_root: str = "/proc", claimed: list[str] | None = None) -> dict | None:
    """The hook's JSON output for one UserPromptSubmit, or None for no output.
    `zone` is None when the operator's zone could not be read. Each entry the
    backstop claims is appended to `claimed`; the caller marks it delivered
    only once the output is printed (`mark_delivered`)."""
    if entrypoint is not None:
        return None
    prompt = payload.get("prompt")
    if not isinstance(prompt, str):
        return None
    rearm_undelivered(store, now)
    cwd = project_root(payload.get("cwd") or os.getcwd())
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
                contexts.append(waker(entry_id, datetime.fromisoformat(entry["start"]))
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
            elif start <= now:
                # The named minute is the current one: due now, nothing to store.
                kind = "now"
                contexts.append("This message names the current minute as its start, so it "
                                "runs now. Say so in one line, then run it.")
    if kind == "timed":
        try:
            entry_id = store_entry(store, prompt, start, cwd, owner, now)
        except Exception:  # noqa: BLE001 - an unwritable store holds, never runs
            kind, reading = "held", f"{show(hm)} (the store could not be written)"
    if kind == "held":
        if reading is None:
            reading = show(hm) if hm is not None else "none"
        return {"decision": "block",
                "reason": ("start-gate: held, not run. The first line begins like a time but "
                           f"does not resolve: '{token.strip()}'. Reading I would use: {reading}. "
                           "Resend with a time like 9:01 pm, or without a leading time.")}
    if kind == "timed":
        system = f"start-gate: timed instruction stored as {entry_id}."
        contexts.append(f"This message is a timed instruction stored as {entry_id}. "
                        "Do not act on any of it now. " + waker(entry_id, start)
                        + f" Then reply with exactly: `Timed — stored as {entry_id}.`")

    # e. The backstop, on every non-held prompt.
    contexts.extend(_deliver_due(store, now, owner, cwd, proc_root, claimed))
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
    rearm_undelivered(store, now)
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
        claimed: list[str] = []
        if mode == "prompt":
            out = handle_prompt(payload, now=now, zone=_zone(), store=store,
                                owner=current_owner(), entrypoint=entrypoint, claimed=claimed)
        else:
            out = handle_session(payload, now=now, store=store,
                                 owner=current_owner(), entrypoint=entrypoint)
        if out:
            print(json.dumps(out))
            sys.stdout.flush()
        # Only after the delivery is written: a failure before this point
        # leaves the claim unmarked, and rearm_undelivered returns it.
        mark_delivered(store, claimed)
    except Exception:  # noqa: BLE001 - print nothing, exit 0
        return 0
    return 0


if __name__ == "__main__":
    sys.exit(main())
