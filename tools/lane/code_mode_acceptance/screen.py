"""tmux screen reading and dialog answering for the Code Mode acceptance driver
(harmonic-forge#1644).

The trust dialog, the Code Mode opt-in, each REPL approval and each inner-call
countdown are answered with a one-time Yes, never "don't ask again"; every
answer goes to the caller's `log` (the driver writes `<run>/answers.jsonl`).
"""
from __future__ import annotations

import re
import time
from typing import Callable

import proc
from builders import Blocked, Session

POLL_SECONDS = 2.0

#: `log(session, row, kind, keys, screen)`, the driver's answer log.
AnswerLog = Callable[..., None]

_BUSY_RE = re.compile(r"esc to interrupt", re.IGNORECASE)
_PERMISSION_RE = re.compile(r"Do you want to (proceed|run|make|allow|create|execute)", re.IGNORECASE)
_YES_RE = re.compile(r"^\s*(?:❯\s*)?(?:\d+\.\s*)?Yes\s*$")


def classify_screen(screen: str, mode: str) -> tuple[str, re.Pattern] | None:
    """The dialog on screen and the option to choose, or None."""
    if "Yes, I trust this folder" in screen:
        return "trust", re.compile(r"Yes, I trust this folder")
    if "Yes, turn on Code Mode" in screen:
        if mode == "code":
            return "code_mode", re.compile(r"Yes, turn on Code Mode")
        return "code_mode_declined", re.compile(r"No, start without it")
    if _PERMISSION_RE.search(screen) or any(_YES_RE.match(line) for line in screen.splitlines()):
        if not any(_YES_RE.match(line) for line in screen.splitlines()):
            return None
        # The dialog's own block: below the last full-width rule that is not
        # the pane's bottom border (which ends with the session name). The
        # row prompt and the tool header above it never decide the kind
        # (harmonic-forge#1644 pass 2, survivors 1-2).
        lines = screen.splitlines()
        rules = [i for i, line in enumerate(lines)
                 if line.strip().startswith("\u2500" * 8) and not re.search(r"\w", line)]
        block = "\n".join(lines[rules[-1] + 1:]) if rules else screen
        if "Yes runs Claude's code" in block:
            kind = "repl"
        elif "will automatically block this request" in block:
            kind = "countdown"
        else:
            kind = "permission"
        return kind, _YES_RE
    return None


def option_keys(screen: str, target: re.Pattern) -> list[str]:
    """The keys that move the dialog cursor (`❯`) to `target` and confirm it.
    Never a "don't ask again" option: `target` matches a bare Yes."""
    lines = screen.splitlines()
    want = next((i for i, line in enumerate(lines) if target.search(line)), None)
    if want is None:
        return []
    cursors = [i for i, line in enumerate(lines) if "❯" in line and abs(i - want) <= 8]
    if not cursors:
        return ["Enter"]
    at = min(cursors, key=lambda i: abs(i - want))
    step = "Down" if want > at else "Up"
    return [step] * abs(want - at) + ["Enter"]


def tmux_exists(name: str) -> bool:
    return proc.run(["tmux", "has-session", "-t", "=" + name]).returncode == 0


def pane_target(name: str) -> str:
    """An exact-match pane target: tmux reads `=name` as a session target
    only, and `capture-pane`/`send-keys` refuse it ("can't find pane")."""
    return "=" + name + ":"


def capture_pane(name: str) -> str:
    """The pane's text; a failed read raises, so it never reads as a quiet screen."""
    done = proc.run(["tmux", "capture-pane", "-p", "-t", pane_target(name)], timeout=30)
    if done.returncode != 0:
        raise Blocked(f"tmux capture-pane {name}: {done.stderr.strip()}")
    return done.stdout


def send_keys(name: str, *keys: str, literal: bool = False) -> None:
    proc.run(["tmux", "send-keys", "-t", pane_target(name), *(["-l"] if literal else []), *keys],
             timeout=30)


def type_line(name: str, text: str) -> None:
    """Type `text` literally, then Enter."""
    send_keys(name, text, literal=True)
    time.sleep(0.5)
    send_keys(name, "Enter")


def answer_dialogs(session: Session, row: str | None, screen: str, log: AnswerLog) -> bool:
    """Answer the dialog on `screen`, if any, and log the answer."""
    found = classify_screen(screen, session.mode)
    if found is None:
        return False
    kind, target = found
    keys = option_keys(screen, target)
    if not keys:
        return False
    for key in keys:
        send_keys(session.name, key)
    log(session, row, kind, keys, screen)
    time.sleep(1.0)
    return True


def wait_idle(session: Session, row: str | None, limit: float, log: AnswerLog,
              settle: float = 8.0) -> bool:
    """Answer dialogs until the pane is quiet (no spinner, no dialog) for
    three polls past `settle` seconds; False on `limit`."""
    start, quiet = time.time(), 0
    while time.time() - start < limit:
        if not tmux_exists(session.name):
            return True
        screen = capture_pane(session.name)
        if answer_dialogs(session, row, screen, log):
            quiet = 0
            continue
        quiet = 0 if _BUSY_RE.search(screen) else quiet + 1
        if quiet >= 3 and time.time() - start >= settle:
            return True
        time.sleep(POLL_SECONDS)
    return False
