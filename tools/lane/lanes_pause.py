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

Every verb ends with one of three answers, read from tmux and systemd at that
moment and never from the record: all paused, all running, or not known. A mix,
a lane halfway and a question that got no answer are all "not known".

Exit 0: done. 1: the lanes are not known to be in the state asked for.
2: refused.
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
ALL_PAUSED = "All lanes are paused."
ALL_RUNNING = "All lanes are running."
NOT_KNOWN = "Not known: the lanes could not be confirmed all paused or all running."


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


def lane_scopes() -> tuple[set[str], bool]:
    """(the scope of every pane, whether that is all of them). A pane whose
    process has ended is no lane."""
    code, out, err = run(["tmux", "list-panes", "-a", "-F", "#{pane_pid}"])
    if code:
        return set(), "no server running" in err
    scopes: set[str] = set()
    complete = True
    for pid in out.split():
        try:
            scope = scope_of(pid)
        except (FileNotFoundError, ProcessLookupError):
            continue
        except OSError:
            scope = None
        if scope:
            scopes.add(scope)
        else:
            complete = False
    return scopes, complete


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


def answer() -> str:
    """How the lanes are now, as one of the three answers."""
    stopped = stopped_scopes()
    if stopped is None:
        return NOT_KNOWN
    if not stopped:
        return ALL_RUNNING
    lanes, complete = lane_scopes()
    if complete and lanes <= stopped.keys() and set(stopped.values()) == {"frozen"}:
        return ALL_PAUSED
    return NOT_KNOWN


def record_path() -> Path:
    return Path.home() / RECORD_RELPATH


def load_record() -> set[str] | None:
    """The scopes Pause froze, or None when the record is missing or damaged."""
    try:
        data = json.loads(record_path().read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None
    ok = isinstance(data, list) and all(isinstance(name, str) and SCOPE.fullmatch(name) for name in data)
    return set(data) if ok else None


def save_record(record: set[str]) -> None:
    path = record_path()
    fd, tmp = tempfile.mkstemp(dir=path.parent, prefix=path.name + ".")
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as handle:
            json.dump(sorted(record), handle, indent=1)
            handle.flush()
            os.fsync(handle.fileno())
        os.replace(tmp, path)
    except OSError:
        os.unlink(tmp)
        raise


def pause(keep: tuple[int, ...]) -> tuple[int, str]:
    if scope_of("self"):
        return 2, "Refused: this runs inside a tmux pane, which would freeze itself. Nothing was paused."
    lanes, _ = lane_scopes()
    record = load_record()
    if record is None:
        already = stopped_scopes()
        if already is None:
            # A new record would leave out the lanes that are already paused.
            return 1, "Nothing was paused: systemd did not say which lanes already are. Press Pause again."
        record = set(already)
    save_record(record | lanes)
    # One call for each lane, as in Resume: a lane that hangs the call stops no other.
    for scope in sorted(lanes):
        run(["systemctl", "--user", "freeze", scope], keep=keep)
    now = answer()
    return (0, now) if now == ALL_PAUSED else (1, f"{now} Press Pause again.")


def resume(keep: tuple[int, ...]) -> tuple[int, str]:
    record = load_record()
    if record is None:
        stopped = stopped_scopes()
        if stopped is None:
            # A new, empty record would hide the lanes that are still paused.
            return 1, "Nothing was resumed: systemd did not say which lanes are paused. Press Resume again."
        record = set(stopped)
    for scope in sorted(record):
        run(["systemctl", "--user", "thaw", scope], keep=keep)
    after = states(sorted(record))
    try:
        save_record({scope for scope in record if after[scope] not in ("running", "closed")})
    except OSError:
        pass  # The old record stays. It names every lane still paused, and thawing a running one does nothing.
    now = answer()
    return (0, now) if now == ALL_RUNNING else (1, f"{now} Press Resume again.")


def status() -> tuple[int, str]:
    now = answer()
    return (1 if now == NOT_KNOWN else 0), now


def press(verb: str) -> tuple[int, str]:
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
        return 1, f"{verb.capitalize()} could not finish: {exc.strerror or type(exc).__name__}."


def show(code: int, line: str) -> None:
    """The result as one phone notice, then on the desktop. Neither changes the
    exit code. The notice crosses a public service: the line names no lane."""
    try:
        ntfy.notify(line, str(Path.home() / ntfy.REMINDER_TOPIC_RELPATH), title="Lanes", label="lanes-pause: ")
    except Exception as exc:  # noqa: BLE001 - a missed notice never fails a pause
        print(f"lanes-pause: notice not sent: {type(exc).__name__}", file=sys.stderr)
    if code:
        argv, timeout = ["kdialog", "--title", "Lanes", "--error", line], None
    else:
        argv, timeout = ["kdialog", "--title", "Lanes", "--passivepopup", line, "8"], DIALOG_SECONDS
    shown, _, err = run(argv, timeout)
    if shown:
        print(f"lanes-pause: dialog not shown: {err.strip() or shown}", file=sys.stderr)


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("verb", choices=("pause", "resume", "status"))
    parser.add_argument("--desktop", action="store_true", help="also send a phone notice and show a dialog")
    args = parser.parse_args(argv)
    code, line = press(args.verb)
    print(line)
    if args.desktop:
        show(code, line)
    return code


if __name__ == "__main__":
    raise SystemExit(main())
