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
  if the unlink fails.
- After afk is off and the queue is drained (harmonic-forge#1794), interactive
  `off` also lists the open `operator` and `bg` task-list entries of every live
  Claude Code session (`~/.claude/sessions/<pid>.json`, checked against
  `/proc`) and of the typing session, one group per session labeled with lane
  and cwd, read file by file, inside one message budget; accepted losses: a
  session whose window was closed and a session's pre-`/clear` store are not
  listed.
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
from collections import namedtuple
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


#: harmonic-forge#1794: the whole `/afk off` message stays under the 10,000-character
#: UserPromptSubmit cap; every line is clipped to `LINE_LIMIT`.
MESSAGE_BUDGET = 9000
LINE_LIMIT = 400
_SESSION_ID = re.compile(r"[A-Za-z0-9_-]{1,128}")
_RECORD_NAME = re.compile(r"\d+\.json")
Session = namedtuple("Session", "session_id lane cwd pid shared")
Drained = namedtuple("Drained", "archive archive_error")


def _proc_environ(proc_root: str, pid: int) -> dict[str, str] | None:
    """`<proc_root>/<pid>/environ` as a dict, or None when it cannot be read."""
    try:
        with open(f"{proc_root}/{pid}/environ", "rb") as fh:
            data = fh.read()
    except OSError:
        return None
    env = {}
    for item in data.split(b"\0"):
        key, sep, value = item.partition(b"=")
        if sep:
            env[key.decode(errors="replace")] = value.decode(errors="replace")
    return env


def _live_sessions(home: Path, proc_root: str) -> tuple[list[Session], list[str]]:
    """Every live Claude Code session in Claude Code's own registry,
    `<home>/.claude/sessions/<pid>.json`, plus failure lines. A record counts only
    when its pid is a live `claude` process started at the record's `procStart`,
    its `pid` field names its own file, and its `sessionId` is a plain id; a stale
    record is skipped silently. A missing registry is no live sessions."""
    try:
        import session_model  # noqa: PLC0415
        from tasklist_owed import SHARED_LIST_ENV  # noqa: PLC0415
    except Exception as exc:  # noqa: BLE001 - one failure line, the typing session still reads
        return [], [f"live sessions not read ({type(exc).__name__})"]
    registry = home / ".claude" / "sessions"
    try:
        names = sorted(p.name for p in registry.iterdir())
    except FileNotFoundError:
        return [], []
    except OSError as exc:
        return [], [f"live sessions not read ({type(exc).__name__})"]
    sessions, unreadable = [], 0
    for name in names:
        if not _RECORD_NAME.fullmatch(name):
            continue
        pid = int(name[:-len(".json")])
        start = session_model.process_start(pid, proc_root)
        if start is None or session_model.claude_pid(proc_root, pid=pid) != pid:
            continue
        try:
            record = json.loads((registry / name).read_text(encoding="utf-8"))
        except (OSError, ValueError):
            unreadable += 1
            continue
        if not isinstance(record, dict):
            unreadable += 1
            continue
        if record.get("pid") != pid:
            continue
        if str(record.get("procStart")) != start:
            continue
        sid = record.get("sessionId")
        if not isinstance(sid, str) or not _SESSION_ID.fullmatch(sid):
            continue
        env = _proc_environ(proc_root, pid)
        lane = "?" if env is None else (_lane_digit(env.get("LANE")) or "none")
        shared = bool(env and env.get(SHARED_LIST_ENV, "").strip())
        cwd = record.get("cwd")
        if not isinstance(cwd, str):
            try:
                cwd = os.readlink(f"{proc_root}/{pid}/cwd")
            except OSError:
                cwd = None
        sessions.append(Session(sid, lane, cwd, pid, shared))
    failures = [f"{unreadable} live-session records unreadable"] if unreadable else []
    return sessions, failures


def _read_store(store: Path) -> tuple[list[dict], int, str | None]:
    """A task store read file by file: (entries, unreadable-file count, first
    exception type). One bad file never hides the others; each entry carries
    `_mtime` and `_name`."""
    if not store.exists():
        return [], 0, None
    try:
        paths = sorted(p for p in store.iterdir() if p.suffix == ".json")
    except OSError as exc:
        return [], 1, type(exc).__name__
    entries, unreadable, first = [], 0, None
    for path in paths:
        try:
            data = json.loads(path.read_text(encoding="utf-8"))
            mtime = path.stat().st_mtime
        except (OSError, ValueError) as exc:
            unreadable += 1
            first = first or type(exc).__name__
            continue
        if not isinstance(data, dict):
            unreadable += 1
            first = first or "TypeError"
            continue
        data["_mtime"], data["_name"] = mtime, path.name
        entries.append(data)
    return entries, unreadable, first


def _owed_listing(home: Path, session_id: object, cwd: object,
                  proc_root: str) -> tuple[str | None, list[str]]:
    """The counts sentence (None when no group line was written) and the group
    lines: the open `operator` and `bg` entries of the typing session (first) and
    of every live session. The only dedupe is the typing session's own id among
    the live records; entries are never deduped by issue key (R-0413)."""
    from tasklist_owed import OPEN_STATUSES, SHARED_LIST_ENV  # noqa: PLC0415
    live, lines = _live_sessions(home, proc_root)
    sessions = []
    if isinstance(session_id, str) and _SESSION_ID.fullmatch(session_id):
        sessions.append((Session(session_id, _lane_digit(os.environ.get("LANE")) or "none",
                                 cwd if isinstance(cwd, str) else None, None,
                                 bool(os.environ.get(SHARED_LIST_ENV, "").strip())), True))
        live = [s for s in live if s.session_id != session_id]
    sessions += [(s, False) for s in sorted(live, key=lambda s: (s.lane, s.cwd or "", s.session_id))]
    tasks_dir = home / ".claude" / "tasks"
    operator = background = 0
    for session, this in sessions:
        body = []
        if session.shared:
            body.append(f"  shared task list ({SHARED_LIST_ENV}) not read")
        else:
            entries, unreadable, first = _read_store(tasks_dir / session.session_id)
            owed = []
            for entry in entries:
                metadata = entry.get("metadata")
                owner = metadata.get("owner") if isinstance(metadata, dict) else None
                if entry.get("status") in OPEN_STATUSES and owner in ("operator", "bg"):
                    owed.append((owner, entry))
            owed.sort(key=lambda item: (item[0] != "operator", -item[1]["_mtime"], item[1]["_name"]))
            for owner, entry in owed:
                if owner == "operator":
                    operator += 1
                    body.append(f"  waiting on you: {json.dumps(entry.get('subject'))}")
                else:
                    background += 1
                    body.append(f"  background: {json.dumps(entry.get('subject'))}; "
                                f"bg_ref: {json.dumps(entry['metadata'].get('bg_ref'))}")
            if unreadable:
                body.append(f"  {unreadable} task file(s) unreadable ({first})")
        if body:
            lines.append(f"Session {session.session_id[:8]}, lane {session.lane}, "
                         f"cwd {json.dumps(session.cwd)}{' (this session)' if this else ''}:")
            lines += body
    if not lines:
        return None, []
    return (f"{operator} task-list entries wait on you, {background} background "
            f"({len(sessions)} live sessions)"), lines


def _clamp(lines: list[str]) -> str:
    """The one budget over the whole message: every line clipped to `LINE_LIMIT`,
    line 1 always kept, then lines in order while the total fits."""
    def clip(line: str) -> str:
        return line if len(line) <= LINE_LIMIT else line[:LINE_LIMIT - 1] + "…"
    kept = [clip(lines[0])]
    total = len(kept[0])
    for i, line in enumerate(lines[1:], 1):
        line = clip(line)
        if total + 1 + len(line) > MESSAGE_BUDGET - 80:
            kept.append(f"+{len(lines) - i} more lines not shown (message budget)")
            break
        kept.append(line)
        total += 1 + len(line)
    return "\n".join(kept)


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


def _drain_state() -> Drained | str:
    """One critical section: remove the state, then rename the whole queue
    (every workspace) to `drained-<UTC ts>.jsonl`. The rename is atomic, so
    each line is drained exactly once and nothing is truncated in place.
    Returns the STILL ON message, or what was drained."""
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
            return Drained(None, type(exc).__name__)
    # No post-lock is_on() re-check: the unlink above succeeded (or raised),
    # and a concurrent `/afk on` after the lock must not suppress the listing
    # of the queue this call already archived.
    return Drained(archive, None)


def _read_archive(archive: Path | None) -> tuple[list[str], str | None]:
    """The archived queue's lines as numbered data, or the read-error text."""
    entries: list[str] = []
    if archive is None:
        return entries, None
    try:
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
        return [], f"{type(exc).__name__}: {exc}"
    return entries, None


def _heads(drained: Drained, entries: list[str], read_error: str | None,
           owed: str | None) -> list[str]:
    """The head line (with the owed sentence written in, before any exception
    text), then the queue listing and the rerun sentence. Pure; with `owed` None
    every head is the pre-harmonic-forge#1794 text."""
    archive = drained.archive
    if drained.archive_error is not None:
        head = (f"afk is OFF; the queue could not be archived ({drained.archive_error}). "
                f"It is still at {queue_path()}.")
        return [head + (f" {owed[:1].upper()}{owed[1:]}." if owed else "")]
    tail = f"; {owed}" if owed else ""
    if archive is None:
        return [f"afk is OFF. Nothing was queued{tail}."]
    if read_error is not None:
        if owed is None:
            return [f"afk is OFF; queue archived to {archive}, could not be read ({read_error})."]
        return [f"afk is OFF; queue archived to {archive}; {owed}; it could not be read ({read_error})."]
    if not entries:
        return [f"afk is OFF. Nothing was queued (empty archive {archive}){tail}."]
    return [f"afk is OFF. {len(entries)} queued command(s), every workspace "
            f"(archived to {archive}){tail}:", *entries, RERUN_SENTENCE]


def _off(payload: dict, proc_root: str = "/proc") -> str:
    """Turn afk off and drain the queue first, then list what is owed. Never
    raises once the state is removed: a hook killed during the listing still
    leaves afk off."""
    drained = _drain_state()
    if isinstance(drained, str):
        return drained
    try:
        owed, groups = _owed_listing(Path.home(), payload.get("session_id"),
                                     payload.get("cwd"), proc_root)
    except Exception as exc:  # noqa: BLE001 - the listing is best effort
        owed, groups = f"task lists not read ({type(exc).__name__})", []
    try:
        entries, read_error = _read_archive(drained.archive)
        return _clamp(_heads(drained, entries, read_error, owed) + groups)
    except Exception as exc:  # noqa: BLE001 - afk is already off (#12)
        message = f"afk is OFF. The message could not be built ({type(exc).__name__})."
        if drained.archive is not None:
            message += f" Queue archived to {json.dumps(str(drained.archive))}."
        return message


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


def toggle(payload: dict, entrypoint: str | None, now: float | None = None,
           proc_root: str = "/proc") -> str | None:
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
        return _off(payload, proc_root)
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
