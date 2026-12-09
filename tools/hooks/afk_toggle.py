#!/usr/bin/env python3
"""The operator's `/afk` toggle (harmonic-forge#1338): UserPromptSubmit.

The operator types `/afk on`, `/afk off` or `/afk status` (a bare `/afk` is
`status`) as the WHOLE prompt. As with `/auto-ae` (`auto_ae_toggle.py`), the
harness delivers that raw text with no envelope, so the match is exact:
surrounding whitespace stripped, nothing else on the line, bounded length.
Only operator-typed text fires `UserPromptSubmit` (R-0117); the same text
inside a longer prompt, from a tool result or from a file changes nothing.

- `off` is honored from anywhere, first: turning afk off is always safe. It
  unlinks `~/.claude/state/afk/state.json` and, in the same lock every
  queue append takes, renames `queue.jsonl` to `drained-<UTC ts>.jsonl`.
  From a non-interactive entrypoint (`_interactive`), `off` only removes the
  state: the queue is neither archived nor listed and stays for the
  operator's interactive `/afk off`. Interactively it then lists every line from every workspace, exactly once, as data
  (time, original cwd, JSON-escaped command), never as runnable shell. If the archive cannot be
  read it says afk is off and names the archive path. It says "STILL ON"
  if the unlink fails. Every interactive OFF result then lists the open
  task-list entries owned by `operator`, and separately by `bg`, from the
  session stores under `~/.claude/tasks/` written in the last 7 days, one
  line per issue key (its newest entry decides, whatever its status or owner),
  newest first, inside `MESSAGE_BUDGET`, with every read failure named
  (harmonic-forge#1794): the defer queue never holds an
  operator-only step such as a FORCE or BATCH line, so a bare "Nothing was
  queued" read as "nothing is owed".
- `on` and `status` also need an interactive entrypoint (`_interactive`, as
  `auto_ae_toggle.py`). `on` writes `{"on": true, "since": <iso>}` atomically
  under the lock, in any LANE or none. `status` writes nothing.
- Every outcome prints one `systemMessage`, also given to the session as
  `additionalContext`. Any internal error writes nothing.

While afk is on, `afk_defer.py` turns every `ask` from `batch_auth.decide()`
into a deny plus one queue line.
"""
from __future__ import annotations

import fcntl
import json
import os
import re
import subprocess
import sys
import tempfile
import time
import uuid
from datetime import datetime
from pathlib import Path

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE))

STATE_RELDIR = Path(".claude") / "state" / "afk"
MAX_PROMPT = 16
RERUN_SENTENCE = ("Ask the session to re-run any of these; do not paste them into a "
                  "terminal (hooks would not run).")
_COMMAND = re.compile(r"/afk(?:[ \t]+(on|off|status))?")
_MENTION = re.compile(r"^\s*/afk\b", re.I)


def state_dir() -> Path:
    return Path.home() / STATE_RELDIR


def state_path() -> Path:
    return state_dir() / "state.json"


def queue_path() -> Path:
    return state_dir() / "queue.jsonl"


def is_on() -> bool:
    return state_path().exists()


def workspace_of(cwd: str | None) -> str:
    """The git toplevel of `cwd`, else `cwd` itself resolved."""
    cwd = cwd or os.getcwd()
    try:
        out = subprocess.run(["git", "-C", cwd, "rev-parse", "--show-toplevel"],
                             capture_output=True, text=True, timeout=5)
        if out.returncode == 0 and out.stdout.strip():
            return str(Path(out.stdout.strip()).resolve())
    except Exception:  # noqa: BLE001 - fall back to the cwd itself
        pass
    return str(Path(cwd).resolve())


class Locked:
    """The one critical section for the afk state and queue: every queue
    append (`afk_defer.py`) and `off` take it."""

    def __enter__(self):
        d = state_dir()
        d.mkdir(parents=True, exist_ok=True)
        self._lock = (d / "afk.lock").open("a")
        fcntl.flock(self._lock.fileno(), fcntl.LOCK_EX)
        return self

    def __exit__(self, *exc):
        self._lock.close()
        return False


def _atomic_write(path: Path, text: str) -> None:
    """A unique temp file renamed into place. Callers hold `Locked`."""
    fd, tmp = tempfile.mkstemp(dir=path.parent, prefix=path.name + ".")
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as handle:
            handle.write(text)
        os.replace(tmp, path)
    except BaseException:
        Path(tmp).unlink(missing_ok=True)
        raise


def append_queue(entry: dict) -> bool:
    """Append one line, re-checking under the lock that afk is still on.
    False, writing nothing, when `off` removed the state first."""
    with Locked():
        if not is_on():
            return False
        with queue_path().open("a", encoding="utf-8") as handle:
            handle.write(json.dumps(entry, sort_keys=True) + "\n")
        return True


def _lane_digit(lane: str | None) -> str | None:
    """`1`, `2` or `3` from `LANE`'s value (`1`, `l1`, `L1`), else None."""
    match = re.fullmatch(r"[lL]?([123])", (lane or "").strip())
    return match.group(1) if match else None


def last_action_path(lane: str) -> Path:
    return state_dir() / f"last_action-{lane}.json"


def record_lane_action(lane: str | None = None, now: float | None = None) -> bool:
    """Mark a real lane action (harmonic-forge#1398): called by a posting tool
    after a verified post, never by the belt's heartbeat. One file per lane, so a
    Lane 2 post never resets Lane 1's afk idle clock. Never raises; a session with
    no `LANE` records nothing. Returns whether a record was written."""
    digit = _lane_digit(os.environ.get("LANE") if lane is None else lane)
    if digit is None:
        return False
    try:
        with Locked():
            _atomic_write(last_action_path(digit),
                          json.dumps({"lane": digit, "at": time.time() if now is None else now}))
        return True
    except Exception as exc:  # noqa: BLE001 - a liveness note must never fail a post
        try:
            print(f"[afk] lane action not recorded: {type(exc).__name__}: {exc}", file=sys.stderr)
        except Exception:  # noqa: BLE001 - a closed stderr must not fail a confirmed post
            pass
        return False


def last_action_age(lane: str, now: float | None = None) -> float | None:
    """Seconds since this lane's last recorded action, or None when there is none
    (or it is unreadable or future-dated)."""
    digit = _lane_digit(lane)
    if digit is None:
        return None
    try:
        at = float(json.loads(last_action_path(digit).read_text(encoding="utf-8"))["at"])
    except (OSError, ValueError, KeyError, TypeError):
        return None
    age = (time.time() if now is None else now) - at
    return age if age >= 0 else None


IDLE_CUTOFF_SECONDS = 3600


def _afk_since() -> tuple[str, float] | None:
    """The current afk episode: its id (the `episode` `/afk on` minted, else the `since` string
    of an older state file) and the start epoch. The id is random, not a timestamp: an
    `/afk off` and `/afk on` in one UTC second still make a new episode."""
    try:
        state = json.loads(state_path().read_text(encoding="utf-8"))
        since = state["since"]
        return (str(state.get("episode") or since),
                datetime.fromisoformat(since.replace("Z", "+00:00")).timestamp())
    except (OSError, ValueError, KeyError, TypeError, AttributeError):
        return None


def _read_queue() -> list[str]:
    path = queue_path()
    if not path.exists():
        return []
    return [line for line in path.read_text(encoding="utf-8").splitlines() if line.strip()]


def parse(prompt: object) -> str | None:
    """`on`/`off`/`status` when the whole prompt is the command, else None."""
    if not isinstance(prompt, str):
        return None
    text = prompt.strip()
    if len(text) > MAX_PROMPT:
        return None
    match = _COMMAND.fullmatch(text)
    return (match.group(1) or "status") if match else None


def _interactive(entrypoint: str | None) -> bool:
    from batch_provenance import _INTERACTIVE_ENTRYPOINTS  # noqa: PLC0415
    return entrypoint in _INTERACTIVE_ENTRYPOINTS


#: harmonic-forge#1794: Claude Code caps a hook's `systemMessage` and
#: `additionalContext` at 10,000 characters each and shows a file path plus a
#: 2,000-character preview past it, so the whole `/afk off` message stays under this.
MESSAGE_BUDGET = 9000
OWED_OWNERS = ("operator", "bg")
#: One listed line is clipped to this many characters, so one long subject
#: never crowds out the rest (harmonic-forge#1794 preclose pass 1).
LINE_LIMIT = 400
#: A store modified further in the future than this is not trusted to order
#: anything: it is named and skipped (harmonic-forge#1794 preclose pass 1).
FUTURE_SKEW_SECONDS = 300
#: The OFF head `_drain` writes when the queue was empty.
_EMPTY_HEAD = "afk is OFF. Nothing was queued"


def _clip(line: str) -> str:
    return line if len(line) <= LINE_LIMIT else line[:LINE_LIMIT - 1] + "…"


def _store_mtime(store: Path) -> float | None:
    """The newest `*.json` mtime in one task store, read without parsing any entry.
    Raises OSError when the store itself cannot be listed: an unlistable store is
    a read failure, never "out of window" (harmonic-forge#1794 preclose pass 1)."""
    newest = None
    with os.scandir(store) as listing:
        for item in listing:
            if not item.name.endswith(".json"):
                continue
            try:
                mtime = item.stat().st_mtime
            except OSError:
                continue  # removed mid-scan; `read_entries` names a file it cannot read
            newest = mtime if newest is None or mtime > newest else newest
    return newest


def _owed_entries(tasks_dir: Path, now: float) -> tuple[list[str], list[str], list[str]]:
    """Operator lines, background lines and failure lines from the task stores
    under `tasks_dir` written in the last `PRUNE_AFTER_DAYS` (harmonic-forge#1794).

    Every entry of every store in the window is ordered newest first by its own
    mtime. The newest entry for an issue key decides that key, whatever its status
    or owner, so a key a resumed session completed or reassigned is not listed
    from an older store. `tasks_dir` is always passed to `read_entries`: its
    default is bound to the real HOME at import. Subjects and `bg_ref`s are
    data, printed JSON-escaped."""
    try:
        import tasklist_owed  # noqa: PLC0415
    except Exception as exc:  # noqa: BLE001 - the toggle must still turn afk off
        return [], [], [f"task lists not read: tasklist_owed unavailable ({type(exc).__name__})"]
    window = tasklist_owed.PRUNE_AFTER_DAYS * 86400
    failures: list[str] = []
    try:
        candidates = [p for p in tasks_dir.iterdir() if p.is_dir()] if tasks_dir.is_dir() else []
    except OSError as exc:
        return [], [], [f"task lists not read: {tasks_dir} ({type(exc).__name__})"]
    rows = []
    for store in sorted(candidates):
        try:
            mtime = _store_mtime(store)
        except OSError as exc:
            failures.append(f"could not read task store {store.name} ({type(exc).__name__})")
            continue
        if mtime is None or now - mtime > window:
            continue
        if mtime - now > FUTURE_SKEW_SECONDS:
            failures.append(f"task store {store.name} skipped: modified in the future")
            continue
        try:
            entries = tasklist_owed.read_entries(store.name, tasks_dir)
        except OSError as exc:
            failures.append(f"could not read task store {store.name} ({type(exc).__name__})")
            continue
        rows.extend((float(entry.get("_mtime") or 0), store.name, entry) for entry in entries)
    rows.sort(key=lambda row: row[0], reverse=True)
    groups: dict[str, list[str]] = {owner: [] for owner in OWED_OWNERS}
    seen: set[str] = set()
    for _mtime, store_name, entry in rows:
        subject = str(entry.get("subject") or "")
        ident = tasklist_owed.entry_key(entry) or f"subject:{subject}"
        if ident in seen:
            continue
        seen.add(ident)
        metadata = entry.get("metadata") or {}
        owner = metadata.get("owner") if isinstance(metadata, dict) else None
        if entry.get("status") not in tasklist_owed.OPEN_STATUSES or owner not in OWED_OWNERS:
            continue
        line = f"session {store_name[:8]}: {json.dumps(subject)}"
        if owner == "bg":
            line += f"; bg_ref: {json.dumps(metadata.get('bg_ref'))}"
        groups[owner].append(_clip(line))
    return groups["operator"], groups["bg"], failures


def _with_owed(message: str, tasks_dir: Path, now: float) -> str:
    """`message` (an OFF result) plus the task-list entries waiting on the
    operator, inside `MESSAGE_BUDGET` (harmonic-forge#1794). Queue lines and
    read-failure lines are never dropped: a failure says the counts are
    incomplete, so it is shown first and outside the budget. An entry line that
    does not fit is skipped and counted, and later shorter ones still show."""
    try:
        operator, background, failures = _owed_entries(tasks_dir, now)
    except Exception as exc:  # noqa: BLE001 - the toggle must still turn afk off
        return f"{message}\nTask lists not read ({type(exc).__name__})."
    if not (operator or background or failures):
        return message
    if (operator or background) and message.startswith(_EMPTY_HEAD):
        # Anchored to the head `_drain` wrote: queued data is never rewritten.
        message = (f"{_EMPTY_HEAD}; {len(operator)} task-list entries wait on you, "
                   f"{len(background)} background" + message[len(_EMPTY_HEAD):])
    message = "\n".join([message] + [_clip(line) for line in failures])
    room = MESSAGE_BUDGET - len(message) - 80  # 80: the `+N more` line
    if room <= 0:
        if not (operator or background):
            return message
        return (f"{message}\n{len(operator)} task-list entries wait on you, "
                f"{len(background)} background; not shown (message budget).")
    shown: list[str] = []
    used = 0
    hidden = 0
    for header, lines in ((f"Waiting on you ({len(operator)}):", operator),
                          (f"Background, check ({len(background)}):", background)):
        if not lines:
            continue
        if used + len(header) + 1 > room:
            hidden += len(lines)
            continue
        shown.append(header)
        used += len(header) + 1
        for line in lines:
            if used + len(line) + 1 > room:
                hidden += 1
                continue
            shown.append(line)
            used += len(line) + 1
    if hidden:
        shown.append(f"+{hidden} more task-list entries not shown")
    return message + ("\n" + "\n".join(shown) if shown else "")


def _off(payload: dict, now: float | None = None) -> str:
    """`_drain`'s result, plus the open task-list entries waiting on the
    operator whenever afk is reported OFF (harmonic-forge#1794)."""
    message = _drain(payload)
    if message.startswith("afk is STILL ON"):
        return message
    tasks_dir = Path.home() / ".claude" / "tasks"
    return _with_owed(message, tasks_dir, time.time() if now is None else now)


def _drain(payload: dict) -> str:
    """One critical section: remove the state, then rename the whole queue
    (every workspace) to `drained-<UTC ts>.jsonl`. The rename is atomic, so
    each line is drained exactly once and nothing is truncated in place."""
    archive: Path | None = None
    try:
        with Locked():
            state_path().unlink(missing_ok=True)
            if queue_path().exists():
                ts = time.strftime("%Y%m%dT%H%M%SZ", time.gmtime())
                archive = state_dir() / f"drained-{ts}.jsonl"
                n = 1
                while archive.exists():
                    archive = state_dir() / f"drained-{ts}-{n}.jsonl"
                    n += 1
                os.replace(queue_path(), archive)
    except Exception as exc:  # noqa: BLE001
        if is_on():
            return (f"afk is STILL ON: the state file could not be removed ({type(exc).__name__}). "
                    "Remove ~/.claude/state/afk/state.json by hand.")
        if archive is None or not archive.exists():
            return (f"afk is OFF; the queue could not be archived ({type(exc).__name__}). "
                    f"It is still at {queue_path()}.")
    # No post-lock is_on() re-check: the unlink above succeeded (or raised),
    # and a concurrent `/afk on` after the lock must not suppress the listing
    # of the queue this call already archived.
    head = "afk is OFF."
    if archive is None:
        return head + " Nothing was queued."
    try:
        entries = []
        for line in archive.read_text(encoding="utf-8").splitlines():
            if not line.strip():
                continue
            try:
                entry = json.loads(line)
            except ValueError:
                entry = None
            n = len(entries) + 1
            if isinstance(entry, dict):
                entries.append(f"{n}. time: {entry.get('ts') or 'unknown'}; "
                               f"cwd: {json.dumps(entry.get('cwd'))}; "
                               f"command: {json.dumps(entry.get('command'))}")
            else:
                entries.append(f"{n}. unparseable queue line: {json.dumps(line)}")
    except Exception as exc:  # noqa: BLE001
        return (f"afk is OFF; queue archived to {archive}, could not be read "
                f"({type(exc).__name__}: {exc}).")
    if not entries:
        return f"{head} Nothing was queued (empty archive {archive})."
    listing = "\n".join(entries)
    return (f"{head} {len(entries)} queued command(s), every workspace "
            f"(archived to {archive}):\n{listing}\n{RERUN_SENTENCE}")


def _off_headless() -> str:
    """`off` from a non-interactive entrypoint: remove the state only. The
    queue is neither archived nor listed; it stays for the operator's
    interactive `/afk off`."""
    try:
        with Locked():
            state_path().unlink(missing_ok=True)
    except Exception as exc:  # noqa: BLE001
        if is_on():
            return (f"afk is STILL ON: the state file could not be removed ({type(exc).__name__}). "
                    "Remove ~/.claude/state/afk/state.json by hand.")
    if is_on():
        return "afk is STILL ON: the state file could not be removed."
    return ("afk is OFF. The queue was left in place for an interactive `/afk off` "
            "(this entrypoint is not one an operator types into).")


def toggle(payload: dict, entrypoint: str | None, now: float | None = None) -> str | None:
    """The message to show, or None when the prompt is not an `/afk` line."""
    prompt = payload.get("prompt")
    action = parse(prompt)
    if action is None:
        if isinstance(prompt, str) and _MENTION.match(prompt):
            return ("afk: nothing changed. The whole prompt must be exactly `/afk on`, "
                    "`/afk off` or `/afk status`.")
        return None
    if action == "off":
        if not _interactive(entrypoint):
            return _off_headless()
        return _off(payload)
    if not _interactive(entrypoint):
        return (f"afk: nothing changed. The session's entrypoint ({entrypoint or 'unset'}) "
                "is not one an operator types into.")
    if action == "status":
        if not is_on():
            return "afk is OFF."
        try:
            since = json.loads(state_path().read_text(encoding="utf-8")).get("since")
        except Exception:  # noqa: BLE001
            since = None
        return f"afk is ON since {since or 'unknown'}."
    now = time.time() if now is None else now
    since = time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime(now))
    with Locked():
        _atomic_write(state_path(), json.dumps({"on": True, "since": since,
                                                "episode": uuid.uuid4().hex}, sort_keys=True) + "\n")
    return (f"afk is ON since {since}: commands batch_auth would ask about are denied and queued; "
            "`/afk off` lists the queue.")


def main() -> int:
    try:
        payload = json.loads(sys.stdin.buffer.read().decode("utf-8"))
    except Exception:  # noqa: BLE001 - an unreadable payload decides nothing
        return 0
    if not isinstance(payload, dict) or payload.get("hook_event_name") not in (None, "UserPromptSubmit"):
        return 0
    if "tool_name" in payload:
        return 0
    try:
        message = toggle(payload, os.environ.get("CLAUDE_CODE_ENTRYPOINT"))
    except Exception as exc:  # noqa: BLE001 - nothing written
        message = f"afk: nothing changed ({type(exc).__name__})."
    if message:
        print(json.dumps({"systemMessage": message,
                          "hookSpecificOutput": {"hookEventName": "UserPromptSubmit",
                                                 "additionalContext": message}}))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
