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
  and cwd, then the `bg` entries in one closing `Background, check:` group,
  read file by file (never through a symlink), inside one message budget that
  never clips or cuts a queued command mid-line. Line 1 is the whole accounting
  (owed, background, live sessions, `<u> not read`: every record, file or entry
  not read or classified; only a provably stale record is skipped silently);
  failure detail lines may be cut. Accepted losses: a session whose window was
  closed and a session's pre-`/clear` store are not listed.
- `on` and `status` also need an interactive entrypoint (`_interactive`, as
  `auto_ae_toggle.py`). `on` writes `{"on": true, "since": <iso>}` atomically
  under the lock, in any LANE or none. `status` writes nothing.
- Every outcome prints one `systemMessage`, also given to the session as
  `additionalContext`. Any internal error writes nothing.

While afk is on, `afk_defer.py` turns every `ask` from `batch_auth.decide()`
into a deny plus one queue line, and turns the four hooks' unreadable-command
asks (harmonic-forge#2016) the same way.
"""
from __future__ import annotations

import errno
import fcntl
import json
import os
import re
import stat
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
#: UserPromptSubmit cap; every display line is clipped to `LINE_LIMIT` (a queued
#: command never is: it is shown whole or omitted with a pointer to the archive).
MESSAGE_BUDGET = 9000
LINE_LIMIT = 400
_SESSION_ID = re.compile(r"[A-Za-z0-9_-]{1,128}")
_RECORD_NAME = re.compile(r"\d+\.json")
Session = namedtuple("Session", "session_id lane cwd pid shared")
Drained = namedtuple("Drained", "archive archive_error")
#: One message line. `kind`: `display` (clipped, cut by the budget) or `queue` (a queued
#: command: never clipped; cut whole, with a pointer, `ref` = (number, archive line)).
Line = namedtuple("Line", "text kind ref", defaults=("display", None))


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


def _live_sessions(home: Path, proc_root: str) -> tuple[list[Session], list[str], int]:
    """Every live Claude Code session in Claude Code's own registry,
    `<home>/.claude/sessions/<pid>.json`, its failure lines and not-read count. A
    record is skipped silently only as provably stale: a gone pid, a readable
    non-`claude` pid, or a well-typed `pid`/`procStart` that differs. Any other failure on a record
    counts (a missing registry is none; an unlistable one counts 1)."""
    try:
        import session_model  # noqa: PLC0415
        from tasklist_owed import SHARED_LIST_ENV  # noqa: PLC0415
    except Exception as exc:  # noqa: BLE001 - counted, the typing session still reads
        return [], [f"live sessions not read ({type(exc).__name__})"], 1
    registry = home / ".claude" / "sessions"
    try:
        names = sorted(p.name for p in registry.iterdir())
    except FileNotFoundError:
        return [], [], 0
    except Exception as exc:  # noqa: BLE001 - counted
        return [], [f"live sessions not read ({type(exc).__name__})"], 1
    sessions, unreadable = [], 0
    for name in names:
        if not _RECORD_NAME.fullmatch(name):
            continue
        try:
            pid = int(name[:-len(".json")])
            start = session_model.process_start(pid, proc_root)
            if start is None or session_model.claude_pid(proc_root, pid=pid) != pid:
                # Both helpers read a failure as None: re-read so that only a gone pid
                # (ENOENT/ESRCH) or a readable non-claude one is stale; any other failure raises.
                try:
                    open(f"{proc_root}/{pid}/stat", "rb").close()
                    argv, _ = session_model._proc_argv_parent(proc_root, pid)
                except (FileNotFoundError, ProcessLookupError):
                    continue  # stale: the pid is gone
                if start is None or (argv and os.path.basename(argv[0]) == "claude"):
                    raise ValueError("live pid's /proc stat or argv unreadable")
                continue  # stale: readable, and not a claude process
            record = json.loads((registry / name).read_text(encoding="utf-8"))
            field_pid, field_start = record["pid"], record["procStart"]
            if type(field_pid) is not int or not isinstance(field_start, str):
                raise TypeError("pid or procStart mistyped")
            if field_pid != pid or field_start != start:
                continue  # stale: a well-typed field differs
            sid = record["sessionId"]
            if not isinstance(sid, str) or not _SESSION_ID.fullmatch(sid):
                raise ValueError("sessionId")
            env = _proc_environ(proc_root, pid)
            lane = "?" if env is None else (_lane_digit(env.get("LANE")) or "none")
            # None: the environ is unreadable, so whether the list is shared is unknown.
            shared = None if env is None else bool(env.get(SHARED_LIST_ENV, "").strip())
            cwd = record.get("cwd")
            if not isinstance(cwd, str):
                try:
                    cwd = os.readlink(f"{proc_root}/{pid}/cwd")
                except OSError:
                    cwd = None
        except Exception:  # noqa: BLE001 - any failure on a live record is counted
            unreadable += 1
            continue
        sessions.append(Session(sid, lane, cwd, pid, shared))
    failures = [f"{unreadable} live-session records unreadable"] if unreadable else []
    return sessions, failures, unreadable


_SYMLINK = "symlink not followed"


def _read_store(store: Path) -> tuple[list[dict], int, str | None]:
    """A task store read file by file: (entries, unreadable-file count, first
    exception type). One bad file never hides the others; each entry carries
    `_mtime` and `_name`. A symlinked store or task file is never followed out
    of the tasks dir: it counts as unreadable (`symlink not followed`)."""
    try:
        if stat.S_ISLNK(os.lstat(store).st_mode):
            return [], 1, _SYMLINK
    except FileNotFoundError:
        return [], 0, None
    except Exception as exc:  # noqa: BLE001 - counted
        return [], 1, type(exc).__name__
    try:
        paths = sorted(p for p in store.iterdir() if p.suffix == ".json")
    except Exception as exc:  # noqa: BLE001 - counted
        return [], 1, type(exc).__name__
    entries, unreadable, first = [], 0, None
    for path in paths:
        try:
            fd = os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
            with os.fdopen(fd, "rb") as fh:
                info = os.fstat(fh.fileno())
                if not stat.S_ISREG(info.st_mode):
                    raise OSError(errno.EINVAL, "not a regular file")
                data = json.loads(fh.read().decode("utf-8"))
            mtime = info.st_mtime
        except Exception as exc:  # noqa: BLE001 - one bad file never hides the others
            unreadable += 1
            loop = isinstance(exc, OSError) and exc.errno == errno.ELOOP
            first = first or (_SYMLINK if loop else type(exc).__name__)
            continue
        if not isinstance(data, dict):
            unreadable += 1
            first = first or "TypeError"
            continue
        data["_mtime"], data["_name"] = mtime, path.name
        entries.append(data)
    return entries, unreadable, first


def _owed_listing(home: Path, session_id: object, cwd: object,
                  proc_root: str) -> tuple[str | None, list[Line]]:
    """The counts sentence (None when no line was written) and the lines: one
    group per session (the typing session first) with its open `operator`
    entries, then one `Background, check:` group with every open `bg` entry.
    `<u> not read` counts every record, file, entry or session list not read; an
    entry with a non-str `status`, or an open one with a non-str owner or
    non-dict `metadata`, is malformed. The only dedupe is the typing session's
    own id among the live records; entries are never deduped by issue key."""
    from tasklist_owed import OPEN_STATUSES, SHARED_LIST_ENV  # noqa: PLC0415
    live, failures, not_read = _live_sessions(home, proc_root)
    lines = [Line(f) for f in failures]
    sessions = []
    if isinstance(session_id, str) and _SESSION_ID.fullmatch(session_id):
        sessions.append((Session(session_id, _lane_digit(os.environ.get("LANE")) or "none",
                                 cwd if isinstance(cwd, str) else None, None,
                                 bool(os.environ.get(SHARED_LIST_ENV, "").strip())), True))
        live = [s for s in live if s.session_id != session_id]
    sessions += [(s, False) for s in sorted(live, key=lambda s: (s.lane, s.cwd or "", s.session_id))]
    tasks_dir = home / ".claude" / "tasks"
    operator = background = 0
    background_lines = []
    for session, this in sessions:
        body = []
        if session.shared is None:
            not_read += 1
            body.append("  environment unreadable, so the task list mode is unknown; not read")
        elif session.shared:
            not_read += 1
            body.append(f"  shared task list ({SHARED_LIST_ENV}) not read")
        else:
            entries, unreadable, first = _read_store(tasks_dir / session.session_id)
            owed = []
            for entry in entries:
                try:
                    status, metadata = entry.get("status"), entry.get("metadata", {})
                    owner = metadata.get("owner", "") if isinstance(metadata, dict) else None
                    if not isinstance(status, str) or (
                            status in OPEN_STATUSES and not isinstance(owner, str)):
                        raise TypeError("malformed entry")
                    if status in OPEN_STATUSES and owner in ("operator", "bg"):
                        owed.append((owner, entry["_mtime"], entry["_name"],
                                     json.dumps(entry.get("subject")),
                                     json.dumps(metadata.get("bg_ref"))))
                except Exception:  # noqa: BLE001 - a malformed entry is counted
                    unreadable += 1
                    first = first or "malformed entry"
            owed.sort(key=lambda item: (-item[1], item[2]))
            for owner, _mtime, _name, subject, bg_ref in owed:
                if owner == "operator":
                    operator += 1
                    body.append(f"  waiting on you: {subject}")
                else:
                    background += 1
                    background_lines.append(Line(
                        f"  Session {session.session_id[:8]}, lane {session.lane}: "
                        f"{subject}; bg_ref: {bg_ref}"))
            if unreadable:
                not_read += unreadable
                body.append(f"  {unreadable} task file(s) unreadable ({first})")
        if body:
            lines.append(Line(f"Session {session.session_id[:8]}, lane {session.lane}, "
                              f"cwd {json.dumps(session.cwd)}{' (this session)' if this else ''}:"))
            lines += [Line(text) for text in body]
    if background_lines:
        lines += [Line("Background, check:"), *background_lines]
    if not lines and not not_read:
        return None, []
    return (f"{operator} task-list entries wait on you, {background} background "
            f"({len(sessions)} live sessions; {not_read} not read)"), lines


def _queue_pointer(count: int, ref: tuple[int, int], archive: Path | None) -> str:
    return (f"+{count} queued command(s) not shown (message budget), from number {ref[0]} "
            f"at line {ref[1]} of {json.dumps(str(archive))}; read them there.")


def _clamp(lines: list[Line], archive: Path | None = None) -> str:
    """The one budget over the whole message. Line 1 (the whole accounting, counts
    before any path) is always kept, clipped to `LINE_LIMIT` as every `display`
    line is; a `queue` line is never clipped. Then the other lines in order
    while the total fits; from the first that does not, every later queue line
    is replaced by one pointer to the archive line of the first one cut, and
    every later display line (failure detail included) by one count."""
    def clip(line: str) -> str:
        return line if len(line) <= LINE_LIMIT else line[:LINE_LIMIT - 1] + "…"
    head = clip(lines[0].text)
    rest = [line if line.kind == "queue" else line._replace(text=clip(line.text))
            for line in lines[1:]]
    if len(head) + sum(1 + len(line.text) for line in rest) <= MESSAGE_BUDGET - 80:
        return "\n".join([head] + [line.text for line in rest])
    queued = [line for line in rest if line.kind == "queue"]
    reserve = 0 if not queued else 1 + len(_queue_pointer(
        len(queued), (len(queued), max(line.ref[1] for line in queued)), archive))
    room = MESSAGE_BUDGET - 80 - len(head) - reserve
    kept: list[str | None] = [head]
    cut, queue_cut, queue_at, more, more_at = False, 0, None, 0, None
    for line in rest:
        if not cut and 1 + len(line.text) <= room:
            kept.append(line.text)
            room -= 1 + len(line.text)
        elif line.kind == "queue":
            cut, queue_cut = True, queue_cut + 1
            if queue_at is None:
                queue_at, first_ref = len(kept), line.ref
                kept.append(None)
        else:
            cut, more = True, more + 1
            if more_at is None:
                more_at = len(kept)
                kept.append(None)
    if queue_at is not None:
        kept[queue_at] = _queue_pointer(queue_cut, first_ref, archive)
    if more_at is not None:
        kept[more_at] = f"+{more} more lines not shown (message budget)"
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


def _read_archive(archive: Path | None) -> tuple[list[Line], str | None]:
    """The archived queue's lines as numbered `queue` lines (each with its number
    and archive line), or the read-error text."""
    entries: list[Line] = []
    if archive is None:
        return entries, None
    try:
        for lineno, line in enumerate(archive.read_text(encoding="utf-8").splitlines(), 1):
            if not line.strip():
                continue
            try:
                entry = json.loads(line)
            except ValueError:
                entry = None
            n = len(entries) + 1
            if isinstance(entry, dict):
                text = (f"{n}. time: {entry.get('ts') or 'unknown'}; "
                        f"cwd: {json.dumps(entry.get('cwd'))}; "
                        f"command: {json.dumps(entry.get('command'))}")
                gate = entry.get("gate")
                if isinstance(gate, str) and gate:
                    text += f"; gate: {gate}"
            else:
                text = f"{n}. unparseable queue line: {json.dumps(line)}"
            entries.append(Line(text, "queue", (n, lineno)))
    except Exception as exc:  # noqa: BLE001
        return [], f"{type(exc).__name__}: {exc}"
    return entries, None


def _heads(drained: Drained, entries: list[Line], read_error: str | None,
           owed: str | None) -> list[Line]:
    """The head line (with the owed sentence written in before any path or
    exception text, so a long one never clips the counts), then the queue
    listing and the rerun sentence. Pure; with `owed` None every head is the
    pre-harmonic-forge#1794 text."""
    archive = drained.archive
    tail = f"; {owed}" if owed else ""
    if drained.archive_error is not None:
        if owed is None:
            return [Line(f"afk is OFF; the queue could not be archived ({drained.archive_error}). "
                         f"It is still at {queue_path()}.")]
        return [Line(f"afk is OFF; {owed}; the queue could not be archived "
                     f"({drained.archive_error}). It is still at {queue_path()}.")]
    if archive is None:
        return [Line(f"afk is OFF. Nothing was queued{tail}.")]
    if read_error is not None:
        if owed is None:
            return [Line(f"afk is OFF; queue archived to {archive}, could not be read ({read_error}).")]
        return [Line(f"afk is OFF; {owed}; queue archived to {archive}, "
                     f"could not be read ({read_error}).")]
    if not entries:
        return [Line(f"afk is OFF. Nothing was queued{tail} (empty archive {archive}).")]
    # The rerun sentence leads the listing, so the budget never cuts it.
    return [Line(f"afk is OFF. {len(entries)} queued command(s), every workspace{tail} "
                 f"(archived to {archive}):"), Line(RERUN_SENTENCE), *entries]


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
        return _clamp(_heads(drained, entries, read_error, owed) + groups, drained.archive)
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
