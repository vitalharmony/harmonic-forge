#!/usr/bin/env python3
"""Pause and resume every lane for a video call (harmonic-forge#2136).

    lanes_pause.py pause|resume|status [--desktop]

Each lane is a tmux pane in its own `tmux-spawn-<uuid>.scope`, so
`systemctl --user freeze` stops a lane and everything it started, and `thaw`
lets it carry on where it was. Nothing is killed. GitHub drops a push that is
uploading at the freeze, so the lane must push again.

Pause takes every pane tmux lists, a lane or not, so no window has to be named
and none can be missed.

The record names what Pause froze. It is written before the freeze, so a pause
killed partway can still be resumed. A missing or damaged record never stops
Resume: it then thaws every tmux scope that is not running.

A question tmux or systemd did not answer is never read as an answer: it is
reported as not known, and the exit is 1.

Exit 0: done. 1: a lane is not in the state asked for, or not known to be.
2: refused.

Size analysis: one responsibility, the paused state of the lanes. It belongs
together because pause, resume and status share the record, the scope lookup and
the rule for unanswered questions, and a second copy of any of them could
disagree about which lanes are frozen.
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
SCOPE = re.compile(r"tmux-spawn-[0-9a-f-]+\.scope")
#: No call may hold the lock for ever: a frozen program can leave a caller waiting.
CALL_SECONDS = 20
DIALOG_SECONDS = 10
CLOSED = ("inactive", "failed")
UNKNOWN = "unknown"
#: Why a lane's state is UNKNOWN.
NO_ANSWER = "systemd gave no answer, or it is only partly paused"


def run(argv: list[str], timeout: float | None = CALL_SECONDS, keep: tuple[int, ...] = ()) -> tuple[int, str, str]:
    """(exit code, stdout, stderr). A call that cannot run or finish is 124.
    The child inherits the `keep` descriptors."""
    try:
        done = subprocess.run(argv, capture_output=True, text=True, timeout=timeout, pass_fds=keep)
    except (OSError, subprocess.TimeoutExpired) as exc:
        return 124, "", type(exc).__name__
    return done.returncode, done.stdout, done.stderr


def read_cgroup(pid: str) -> str:
    return Path(f"/proc/{pid}/cgroup").read_text(encoding="utf-8")


def scope_of(pid: str) -> str | None:
    """The tmux scope holding `pid`, or None when it is in no tmux scope."""
    last = read_cgroup(pid).strip().rsplit("/", 1)[-1]
    return last if SCOPE.fullmatch(last) else None


def lane_scopes() -> tuple[dict[str, str], list[str], int]:
    """({scope: lane name}, what cannot be paused, how many of those are not known
    to be running). A pane whose process has ended is no lane."""
    code, out, err = run(["tmux", "list-panes", "-a", "-F",
                          "#{session_name} #{pane_index} #{pane_pid}"])
    if code:
        if "no server running" in err:
            return {}, [], 0
        return {}, [f"tmux did not list the lanes ({err.strip() or code})"], 0
    scopes: dict[str, str] = {}
    problems: list[str] = []
    unsure = 0
    for line in out.splitlines():
        session, index, pid = line.rsplit(" ", 2)
        name = f"{session} pane {int(index) + 1}"
        try:
            scope = scope_of(pid)
        except (FileNotFoundError, ProcessLookupError):
            continue
        except OSError as exc:
            unsure += 1
            problems.append(f"Not known to be paused, its process could not be read ({exc.strerror}): {name}")
            continue
        if scope:
            scopes[scope] = name
        else:
            problems.append(f"NOT paused, still running: {name}")
    return scopes, problems, unsure


def states(scopes: list[str]) -> dict[str, str]:
    """{scope: running | frozen | closed}, or UNKNOWN: systemd did not say, or the
    lane is halfway (`freezing`, `thawing`). Only this function reads systemd's words."""
    found = dict.fromkeys(scopes, UNKNOWN)
    if not scopes:
        return found
    _, out, _ = run(["systemctl", "--user", "show", "-p", "Id,ActiveState,FreezerState", *scopes])
    for block in out.split("\n\n"):
        fields = dict(line.split("=", 1) for line in block.splitlines() if "=" in line)
        if fields.get("Id") in found:
            # A scope that is gone still reads FreezerState=running.
            state = "closed" if fields.get("ActiveState") in CLOSED else fields.get("FreezerState")
            if state in ("running", "frozen", "closed"):
                found[fields["Id"]] = state
    return found


def stopped_scopes() -> dict[str, str] | None:
    """{scope: state} for every tmux scope not known to run, or None when
    systemd did not list them."""
    code, out, _ = run(["systemctl", "--user", "list-units", "--type=scope", "--plain",
                        "--no-legend", "tmux-spawn-*.scope"])
    if code:
        return None
    names = [word for line in out.splitlines() for word in line.split()[:1] if SCOPE.fullmatch(word)]
    return {name: state for name, state in states(names).items() if state not in ("running", "closed")}


def record_path() -> Path:
    return Path.home() / RECORD_RELPATH


def usable(scope: str, entry: object) -> bool:
    if not (SCOPE.fullmatch(scope) and isinstance(entry, dict) and isinstance(entry.get("lane"), str)):
        return False
    since = entry.get("since")
    if since is None:
        return "since" in entry
    if type(since) not in (int, float):
        return False
    try:
        clock(since)
    except (ValueError, OverflowError, OSError):
        return False
    return True


def load_record() -> tuple[dict[str, dict], str]:
    """({scope: {"lane", "since"}}, why it could not be used or ""). A `since`
    of None is a pause whose start is not known."""
    try:
        data = json.loads(record_path().read_text(encoding="utf-8"))
    except FileNotFoundError:
        return {}, "missing"
    except (OSError, ValueError):
        return {}, "damaged"
    ok = isinstance(data, dict) and all(usable(scope, entry) for scope, entry in data.items())
    return (data, "") if ok else ({}, "damaged")


def save_record(record: dict[str, dict]) -> None:
    path = record_path()
    fd, tmp = tempfile.mkstemp(dir=path.parent, prefix=path.name + ".")
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as handle:
            json.dump(record, handle, indent=1, sort_keys=True)
            handle.flush()
            os.fsync(handle.fileno())
        os.replace(tmp, path)
    except OSError:
        os.unlink(tmp)
        raise


def clock(when: float) -> str:
    return datetime.fromtimestamp(when).astimezone().strftime("%b %-d, %-I:%M %p %Z")


def count(number: int) -> str:
    return f"{number} lane{'' if number == 1 else 's'}"


def summary(paused: dict[str, dict], unsure: int = 0) -> str:
    """The first line of every result, and the whole phone notice."""
    said = []
    if paused:
        times = [entry["since"] for entry in paused.values()]
        since = ", start time unknown" if None in times else f" since {clock(min(times))}"
        said.append(f"{count(len(paused))} paused{since}.")
    if unsure:
        said.append(f"Not known whether {count(unsure)} {'is' if unsure == 1 else 'are'} paused.")
    return " ".join(said) or "Lanes are not paused."


def by_lane(record: dict[str, dict]) -> list[tuple[str, dict]]:
    return sorted(record.items(), key=lambda item: item[1]["lane"])


def pause(keep: tuple[int, ...]) -> tuple[int, list[str]]:
    if scope_of("self"):
        return 2, ["Refused: this runs inside a tmux pane, which would freeze itself. Nothing was paused."]
    lanes, problems, unsure = lane_scopes()
    record, problem = load_record()
    if problem:
        already = stopped_scopes()
        if already is None:
            return 1, [f"Nothing was paused: the record of paused lanes is {problem}, and systemd did not say "
                       "which lanes are already paused. Press Pause again."]
        record = {scope: {"lane": lanes.get(scope, "unnamed lane"), "since": None} for scope in already}
    now = time.time()
    before = states(sorted({*record, *lanes}))
    for scope, entry in record.items():
        # It may have run since: its old start time would be a guess.
        if before[scope] == UNKNOWN:
            entry["since"] = None
    for scope, lane in lanes.items():
        # A lane recorded by an earlier pause but running again starts a new pause.
        if scope not in record or before[scope] not in ("frozen", UNKNOWN):
            record[scope] = {"lane": lane, "since": now}
    if record:
        save_record(record)
    # One call for each lane, as in Resume: a lane that hangs the call stops no other.
    for scope in sorted(lanes):
        run(["systemctl", "--user", "freeze", scope], keep=keep)
    after = states(sorted(record))
    paused: dict[str, dict] = {}
    lines: list[str] = []
    for scope, entry in by_lane(record):
        if after[scope] == "frozen":
            paused[scope] = entry
            lines.append(f"Paused: {entry['lane']}")
        elif after[scope] == "closed":
            lines.append(f"Closed, nothing to pause: {entry['lane']}")
        elif after[scope] == UNKNOWN:
            unsure += 1
            problems.append(f"Not known to be paused, {NO_ANSWER}: {entry['lane']}")
        elif scope in lanes:
            problems.append(f"NOT paused, still running: {entry['lane']}")
    return (1 if problems else 0), [summary(paused, unsure), *problems, *lines]


def resume(keep: tuple[int, ...]) -> tuple[int, list[str]]:
    record, problem = load_record()
    if problem:
        stopped = stopped_scopes()
        if stopped is None:
            return 1, ["Resume could not ask systemd which lanes are paused. Press Resume again."]
        record = {scope: {"lane": scope, "since": None} for scope in stopped}
    for scope in sorted(record):
        run(["systemctl", "--user", "thaw", scope], keep=keep)
    after = states(sorted(record))
    left = {scope: entry for scope, entry in record.items() if after[scope] not in ("running", "closed")}
    unsaved = ""
    if record or problem == "damaged":
        try:
            save_record(left)
        except OSError as exc:  # the lanes are thawed: say how they are, not only this
            unsaved = f"The record of paused lanes was not updated: {exc.strerror}."
    paused = {scope: entry for scope, entry in left.items() if after[scope] == "frozen"}
    lines = [f"STILL paused: {entry['lane']}. Press Resume again." for scope, entry in by_lane(paused)]
    lines += [f"Not known to be running, {NO_ANSWER}: {entry['lane']}. Press Resume again."
              for scope, entry in by_lane(left) if scope not in paused]
    if problem and (record or problem == "damaged"):
        lines.append(f"The record of paused lanes was {problem}, so Resume looked at every tmux scope instead.")
    if unsaved:
        lines.append(unsaved)
    lines += [f"{after[scope].capitalize()}: {entry['lane']}" for scope, entry in by_lane(record) if scope not in left]
    return (1 if left else 0), [summary(paused, len(left) - len(paused)), *lines]


def status() -> tuple[int, list[str]]:
    record, problem = load_record()
    lines: list[str] = []
    if problem:
        now = stopped_scopes()
        if now is None:
            return 1, ["systemd did not say which lanes are paused."]
        record = {scope: {"lane": scope, "since": None} for scope in now}
        if record or problem == "damaged":
            lines.append(f"The record of paused lanes is {problem}; Resume still works.")
    else:
        now = states(sorted(record))
    paused = {scope: entry for scope, entry in record.items() if now[scope] == "frozen"}
    unsure = sum(state == UNKNOWN for state in now.values())
    lines += [f"Not known to be paused, {NO_ANSWER}: {entry['lane']}" if now[scope] == UNKNOWN
              else f"{now[scope].capitalize()}: {entry['lane']}" for scope, entry in by_lane(record)]
    return (1 if unsure else 0), [summary(paused, unsure), *lines]


def press(verb: str) -> tuple[int, list[str]]:
    if verb == "status":
        return status()
    try:
        record_path().parent.mkdir(parents=True, exist_ok=True)
        # One press at a time. Released before the notice and the dialog. Each
        # freeze or thaw inherits the lock, so one that outlives a killed press
        # still holds off the next press.
        with record_path().with_suffix(".lock").open("a") as lock:
            fcntl.flock(lock.fileno(), fcntl.LOCK_EX)
            return (pause if verb == "pause" else resume)((lock.fileno(),))
    except OSError as exc:
        return 1, [f"{verb.capitalize()} could not finish: {exc.strerror or type(exc).__name__}."]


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
    args = parser.parse_args(argv)
    code, lines = press(args.verb)
    print("\n".join(lines))
    if args.desktop:
        show(args.verb, code, lines)
    return code


if __name__ == "__main__":
    raise SystemExit(main())
