#!/usr/bin/env python3
"""Pause and resume every lane for a video call (harmonic-forge#2136).

    lanes_pause.py pause|resume|status [--desktop] [--session NAME]...

Each lane is a tmux pane in its own `tmux-spawn-<uuid>.scope`, so
`systemctl --user freeze` stops a lane and everything it started, and `thaw`
lets it carry on where it was. Nothing is killed. GitHub drops a push that is
uploading at the freeze, so the lane must push again.

Pause takes one `--session` for each lane window, the name `lanes-claude
--session` was given. With none it pauses that launcher's default window.

The record names what Pause froze. It is written before the freeze, so a pause
killed partway can still be resumed. A missing or damaged record never stops
Resume: it then thaws every tmux scope that is not running.

Exit 0: done. 1: a lane is not in the state asked for. 2: refused.
"""
from __future__ import annotations

import argparse
import fcntl
import json
import os
import re
import subprocess
import sys
import tempfile
import time
from datetime import datetime
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
import ntfy  # noqa: E402

RECORD_RELPATH = Path(".local") / "state" / "harmonic-forge" / "lanes-paused.json"
#: `lanes-claude`'s own default window, and the sessions it starts beside a window.
DEFAULT_SESSION = "lanes"
BESIDE = ("", "-advisor", "-lane1b")
SCOPE = re.compile(r"tmux-spawn-[0-9a-f-]+\.scope")
#: No call may hold the lock for ever: a frozen program can leave a caller waiting.
CALL_SECONDS = 20
DIALOG_SECONDS = 10
CLOSED = ("inactive", "failed")


def run(argv: list[str], timeout: float | None = CALL_SECONDS) -> tuple[int, str, str]:
    """(exit code, stdout, stderr). A call that cannot run or finish is 124."""
    try:
        done = subprocess.run(argv, capture_output=True, text=True, timeout=timeout)
    except (OSError, subprocess.TimeoutExpired) as exc:
        return 124, "", type(exc).__name__
    return done.returncode, done.stdout, done.stderr


def read_cgroup(pid: str) -> str:
    return Path(f"/proc/{pid}/cgroup").read_text(encoding="utf-8")


def scope_of(pid: str) -> str | None:
    """The tmux scope holding `pid`, or None when it is in no tmux scope."""
    try:
        text = read_cgroup(pid)
    except OSError:
        return None
    last = text.strip().rsplit("/", 1)[-1]
    return last if SCOPE.fullmatch(last) else None


def lane_scopes(windows: list[str]) -> tuple[dict[str, str], list[str], list[str]]:
    """({scope: lane name}, lanes that cannot be paused, other tmux sessions)."""
    code, out, err = run(["tmux", "list-panes", "-a", "-F",
                          "#{session_name} #{pane_index} #{pane_pid}"])
    if code:
        if "no server running" in err or "error connecting" in err:
            return {}, [], []
        return {}, [f"tmux did not list the lanes ({err.strip() or code})"], []
    lane_sessions = {window + suffix for window in windows for suffix in BESIDE}
    scopes: dict[str, str] = {}
    unreadable: list[str] = []
    others: set[str] = set()
    for line in out.splitlines():
        session, index, pid = line.rsplit(" ", 2)
        if session not in lane_sessions:
            others.add(session)
            continue
        name = f"{session} pane {int(index) + 1}"
        scope = scope_of(pid)
        if scope:
            scopes[scope] = name
        else:
            unreadable.append(name)
    return scopes, unreadable, sorted(others)


def states(scopes: list[str]) -> dict[str, str]:
    """{scope: running | frozen | closed | ...}. One systemd did not describe is
    "unknown", which counts as neither frozen nor running."""
    found = dict.fromkeys(scopes, "unknown")
    if not scopes:
        return found
    _, out, _ = run(["systemctl", "--user", "show", "-p", "Id,ActiveState,FreezerState", *scopes])
    for block in out.split("\n\n"):
        fields = dict(line.split("=", 1) for line in block.splitlines() if "=" in line)
        if fields.get("Id") in found:
            # A scope that is gone still reads FreezerState=running.
            closed = fields.get("ActiveState") in CLOSED
            found[fields["Id"]] = "closed" if closed else fields.get("FreezerState", "unknown")
    return found


def stopped_scopes() -> tuple[list[str], bool]:
    """(every tmux scope that is not running, whether systemd answered)."""
    code, out, _ = run(["systemctl", "--user", "list-units", "--type=scope", "--plain",
                        "--no-legend", "tmux-spawn-*.scope"])
    if code:
        return [], False
    names = [word for line in out.splitlines() for word in line.split()[:1] if SCOPE.fullmatch(word)]
    return [name for name, state in states(names).items() if state not in ("running", "closed")], True


def record_path() -> Path:
    return Path.home() / RECORD_RELPATH


def load_record() -> tuple[dict[str, dict], str]:
    """({scope: {"lane", "since"}}, why it could not be used or "")."""
    try:
        data = json.loads(record_path().read_text(encoding="utf-8"))
    except FileNotFoundError:
        return {}, "missing"
    except (OSError, ValueError):
        return {}, "damaged"
    ok = isinstance(data, dict) and all(
        SCOPE.fullmatch(scope) and isinstance(entry, dict) and isinstance(entry.get("lane"), str)
        and type(entry.get("since")) in (int, float) for scope, entry in data.items())
    return (data, "") if ok else ({}, "damaged")


def save_record(record: dict[str, dict]) -> None:
    path = record_path()
    fd, tmp = tempfile.mkstemp(dir=path.parent, prefix=path.name + ".")
    with os.fdopen(fd, "w", encoding="utf-8") as handle:
        json.dump(record, handle, indent=1, sort_keys=True)
        handle.flush()
        os.fsync(handle.fileno())
    os.replace(tmp, path)


def clock(when: float) -> str:
    return datetime.fromtimestamp(when).astimezone().strftime("%b %-d, %-I:%M %p %Z")


def summary(paused: dict[str, dict]) -> str:
    if not paused:
        return "Lanes are not paused."
    since = clock(min(entry["since"] for entry in paused.values()))
    return f"{len(paused)} lane{'s' if len(paused) > 1 else ''} paused since {since}."


def pause(windows: list[str]) -> tuple[int, list[str]]:
    lanes, unreadable, others = lane_scopes(windows)
    if scope_of("self") in lanes:
        return 2, ["Refused: this runs inside a lane, which would freeze itself. Nothing was paused."]
    record, problem = load_record()
    now = time.time()
    if problem:
        already, _ = stopped_scopes()
        record = {scope: {"lane": lanes.get(scope, "unnamed lane"), "since": now} for scope in already}
    before = states(sorted(lanes))
    for scope, lane in lanes.items():
        # A lane recorded by an earlier pause but running again starts a new pause.
        if scope not in record or before[scope] != "frozen":
            record[scope] = {"lane": lane, "since": now}
    paused: dict[str, dict] = {}
    lines: list[str] = []
    running = [f"NOT paused, still running: {name}" for name in unreadable]
    if record:
        save_record(record)
    if lanes:
        run(["systemctl", "--user", "freeze", *sorted(lanes)])
    after = states(sorted(record))
    for scope, entry in sorted(record.items(), key=lambda item: item[1]["lane"]):
        if after[scope] == "frozen":
            paused[scope] = entry
            lines.append(f"Paused: {entry['lane']}")
        elif after[scope] == "closed":
            lines.append(f"Closed, nothing to pause: {entry['lane']}")
        elif scope in lanes:
            running.append(f"NOT paused, still running: {entry['lane']} ({after[scope]})")
    lines += [f"Left running, not a lane: tmux session {name}" for name in others]
    return (1 if running else 0), [summary(paused), *running, *lines]


def resume() -> tuple[int, list[str]]:
    record, problem = load_record()
    lines: list[str] = []
    if problem:
        stopped, answered = stopped_scopes()
        if not answered:
            return 1, ["Resume could not ask systemd which lanes are paused. Press Resume again."]
        record = {scope: {"lane": scope, "since": time.time()} for scope in stopped}
        if record or problem == "damaged":
            lines.append(f"The record of paused lanes is {problem}, so every paused tmux scope was resumed.")
    for scope in sorted(record):
        run(["systemctl", "--user", "thaw", scope])
    after = states(sorted(record))
    left = {scope: entry for scope, entry in record.items() if after[scope] not in ("running", "closed")}
    if record or problem == "damaged":
        save_record(left)
    for scope, entry in sorted(record.items(), key=lambda item: item[1]["lane"]):
        if scope in left:
            lines.insert(0, f"STILL paused: {entry['lane']} ({after[scope]}). Press Resume again.")
        else:
            lines.append(f"{'Closed' if after[scope] == 'closed' else 'Running'}: {entry['lane']}")
    return (1 if left else 0), [summary(left), *lines]


def status() -> tuple[int, list[str]]:
    record, problem = load_record()
    lines: list[str] = []
    if problem:
        stopped, answered = stopped_scopes()
        if stopped or not answered or problem == "damaged":
            lines.append(f"The record of paused lanes is {problem}; Resume still works.")
        if not answered:
            return 1, ["systemd did not say which lanes are paused.", *lines]
        if stopped:
            count = len(stopped)
            return 0, [f"{count} tmux scope{'s' if count > 1 else ''} paused, start time unknown.", *lines]
        return 0, [summary({}), *lines]
    now = states(sorted(record))
    paused = {scope: entry for scope, entry in record.items() if now[scope] not in ("running", "closed")}
    for scope, entry in sorted(record.items(), key=lambda item: item[1]["lane"]):
        lines.append(f"{now[scope].capitalize()}: {entry['lane']}")
    return 0, [summary(paused), *lines]


def show(verb: str, code: int, lines: list[str]) -> None:
    """One phone notice, then the result on the desktop. Neither changes the
    exit code. The notice crosses a public service, so it names no lane."""
    notice = lines[0]
    if code:
        notice += f" {verb.capitalize()} did not finish: look at the desktop."
    try:
        ntfy.notify(notice, str(Path.home() / ntfy.REMINDER_TOPIC_RELPATH), title="Lanes", label="lanes-pause: ")
    except Exception as exc:  # noqa: BLE001 - a missed notice never fails a pause
        print(f"lanes-pause: notice not sent: {type(exc).__name__}", file=sys.stderr)
    text = "\n".join(lines)
    if code:
        argv, timeout = ["kdialog", "--title", "Lanes", "--error", text], None
    else:
        argv, timeout = ["kdialog", "--title", "Lanes", "--passivepopup", text, "8"], DIALOG_SECONDS
    shown, _, err = run(argv, timeout)
    if shown:
        print(f"lanes-pause: dialog not shown: {err.strip() or shown}", file=sys.stderr)


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("verb", choices=("pause", "resume", "status"))
    parser.add_argument("--desktop", action="store_true", help="also send a phone notice and show a dialog")
    parser.add_argument("--session", action="append", metavar="NAME",
                        help=f"a lane window to pause; repeat for each (default: {DEFAULT_SESSION})")
    args = parser.parse_args(argv)
    if args.verb == "status":
        code, lines = status()
    else:
        record_path().parent.mkdir(parents=True, exist_ok=True)
        # One press at a time. Released before the notice and the dialog.
        with record_path().with_suffix(".lock").open("a") as lock:
            fcntl.flock(lock.fileno(), fcntl.LOCK_EX)
            code, lines = pause(args.session or [DEFAULT_SESSION]) if args.verb == "pause" else resume()
    print("\n".join(lines))
    if args.desktop:
        show(args.verb, code, lines)
    return code


if __name__ == "__main__":
    raise SystemExit(main())
