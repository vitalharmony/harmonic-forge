"""The background row's model switch through the `/model` picker's
session-only choice (harmonic-forge#1644, run-5 fix).

`/model <name>` in Claude Code 2.1.353 saves the default model for new
sessions in `~/.claude/settings.json`; run 5's switch rewrote the operator's
global default. The driver therefore sends bare `/model`, waits for the
picker ("Select model" with "s to use this session only"), moves the cursor
to the target's display name and presses `s`. A mid-conversation switch
then asks "Switch model?" with "1. Yes, switch to <name>" under the cursor
(run 6); the driver answers it with Enter, logged like any dialog. The
picker screen, the confirmation and the screen after the switch go to
`answers.jsonl`; a missing picker, option or confirmation is BLOCKED.
"""
from __future__ import annotations

import json
import re
import time
from pathlib import Path

import screen
import segments
from builders import Blocked, Session

PICKER_WAIT = 20.0
SWITCH_WAIT = 30.0

_SESSION_ONLY_RE = re.compile(r"\bs\b[^\n]{0,8}use this session only")
_NUMBERED_RE = re.compile(r"^\s*(?:❯\s*)?(\d+)\.\s")
_ECHO_RE = re.compile(r"^\s*[❯>]\s*/model\s*$")


def display_name(model_id: str) -> str:
    """`claude-sonnet-5-5` -> `Sonnet 5.5`: the family, then the version parts
    joined by dots; a `[..]` suffix and an 8-digit date are dropped."""
    parts = re.sub(r"\[[^\]]*\]$", "", model_id).split("-")
    if parts and parts[0] == "claude":
        parts = parts[1:]
    if parts and re.fullmatch(r"\d{8}", parts[-1]):
        parts = parts[:-1]
    if len(parts) < 2 or not parts[0].isalpha() or not all(p.isdigit() for p in parts[1:]):
        raise Blocked(f"cannot derive a /model picker display name from {model_id!r}")
    return f"{parts[0].capitalize()} {'.'.join(parts[1:])}"


def picker_open(screen_text: str) -> bool:
    return "Select model" in screen_text and bool(_SESSION_ONLY_RE.search(screen_text))


def picker_keys(screen_text: str, display: str) -> list[str]:
    """The keys that move the picker cursor (`❯`) to the line naming
    `display` and choose it for this session only (`s`); [] when the line or
    the cursor is not on screen."""
    lines = screen_text.splitlines()
    top = next((i for i, line in enumerate(lines) if "Select model" in line), None)
    if top is None:
        return []
    label = re.compile(r"^\s*(?:❯\s*)?(?:\d+\.\s*)?(?:[✓✔]\s*)?" + re.escape(display) + r"\b")
    below = range(top + 1, len(lines))
    named = [i for i in below if label.match(lines[i])] or [i for i in below if display in lines[i]]
    cursors = [i for i in below if lines[i].lstrip().startswith("❯") and lines[i].strip("❯ ")]
    if not named or not cursors:
        return []
    want = named[0]
    at = min(cursors, key=lambda i: abs(i - want))
    numbers = [_NUMBERED_RE.match(lines[i]) for i in (want, at)]
    moves = (int(numbers[0].group(1)) - int(numbers[1].group(1)) if all(numbers)
             else want - at)
    return ["Down" if moves > 0 else "Up"] * abs(moves) + ["s"]


def confirm_open(screen_text: str, display: str) -> bool:
    """The "Switch model?" dialog with its Yes line for `display` under the cursor."""
    yes = re.compile(r"^\s*❯\s*1\.\s*Yes, switch to " + re.escape(display) + r"\s*$", re.MULTILINE)
    return "Switch model?" in screen_text and bool(yes.search(screen_text))


def switch_confirmed(screen_text: str, new_records: list[dict], model_id: str,
                     display: str) -> bool:
    """The picker closed and the session reports the new model: the screen
    below the `/model` echo, or a transcript record written since, names it."""
    if "Select model" in screen_text or "Switch model?" in screen_text:
        return False
    lines = screen_text.splitlines()
    echo = max((i for i, line in enumerate(lines) if _ECHO_RE.match(line)), default=-1)
    after = "\n".join(lines[echo + 1:])
    written = "\n".join(json.dumps(r) for r in new_records)
    return any(name in after or name in written for name in (display, model_id))


def switch(session: Session, row_id: str, model_id: str, log: screen.AnswerLog,
           transcript: Path) -> str:
    """Bare `/model`, then the session-only choice of `model_id`. The caller
    has cleared the input line."""
    display = display_name(model_id)
    before = len(segments.load_jsonl(transcript))
    screen.type_line(session.name, "/model")
    deadline = time.time() + PICKER_WAIT
    while not picker_open(text := screen.capture_pane(session.name)):
        if time.time() >= deadline:
            log(session, row_id, "model_picker_absent", [], text)
            screen.send_keys(session.name, "Escape")
            raise Blocked(f"row {row_id}: the /model picker with its session-only option "
                          "never appeared")
        time.sleep(1.0)
    keys = picker_keys(text, display)
    log(session, row_id, "model_picker", keys, text)
    if not keys:
        screen.send_keys(session.name, "Escape")
        raise Blocked(f"row {row_id}: the /model picker shows no {display!r} line under its cursor")
    for key in keys:
        screen.send_keys(session.name, key)
        time.sleep(0.3)
    deadline = time.time() + SWITCH_WAIT
    answered = False
    while True:
        time.sleep(1.0)
        text = screen.capture_pane(session.name)
        if not answered and confirm_open(text, display):
            log(session, row_id, "model_switch_confirm", ["Enter"], text)
            screen.send_keys(session.name, "Enter")
            answered = True
            continue
        if switch_confirmed(text, segments.load_jsonl(transcript)[before:], model_id, display):
            log(session, row_id, "model_switched", [], text)
            return "switched"
        if time.time() >= deadline:
            log(session, row_id, "model_switch_unconfirmed", [], text)
            raise Blocked(f"row {row_id}: the session never reported the switch to {display}")
