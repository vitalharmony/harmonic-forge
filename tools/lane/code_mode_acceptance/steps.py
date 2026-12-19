"""Step sending and the per-step checks of the Code Mode acceptance driver
(harmonic-forge#1644, the run-5 harness fixes).

Run 5 showed three ways a row's prompt could go missing without the driver
noticing: a prompt blocked at UserPromptSubmit goes back into the input box,
so the next row was typed onto it; no row checked that its own prompt reached
the transcript; and a session still alive after `/exit` was ignored. Each
step therefore:

1. clears the input line (`C-u`) and confirms it is empty on screen;
2. after a prompt, confirms the transcript's newest prompt record is this
   row's (`[f1644-row:<id>]`); a blocked prompt's `system` record counts;
3. `/exit` must end the session.

`SettingsGuard` holds the sha256 of `~/.claude/settings.json` from the
start of a run: run 5's `/model <name>` rewrote the operator's global
default model there, so a changed file stops the run as BLOCKED.
"""
from __future__ import annotations

import hashlib
import re
import time
from pathlib import Path

import model_picker
import proc
import screen
import segments
from builders import MARKER, Blocked, Session

PROMPT_TIMEOUT = 300
RECORD_WAIT = 15.0
EXIT_WAIT = 15.0

_RULE_RE = re.compile(r"─{10,}")
_PROMPT_LINE_RE = re.compile(r"^\s*[❯>]\s?(.*)$")
#: An empty input box may show a placeholder suggestion; it is not typed text.
_PLACEHOLDER_RE = re.compile(r'^Try "[^"]*"\s*$')
#: `/model <name>` saves the global default model (Claude Code 2.1.353).
MODEL_ARG_RE = re.compile(r"^\s*/model\s+\S")


def input_text(screen_text: str) -> str | None:
    """The text in the input box, "" when empty, None when no box is on screen.
    The box is the lines between the last two horizontal rules; without
    rules, the last `❯` line."""
    lines = screen_text.rstrip("\n").splitlines()
    rules = [i for i, line in enumerate(lines)
             if line.strip().startswith("─") and _RULE_RE.search(line)]
    body: list[str] | None = None
    if len(rules) >= 2 and rules[-1] - rules[-2] > 1:
        body = lines[rules[-2] + 1:rules[-1]]
    else:
        last = next((line for line in reversed(lines) if line.lstrip().startswith("❯")), None)
        body = [last] if last is not None else None
    if body is None:
        return None
    first = _PROMPT_LINE_RE.match(body[0])
    parts = ([first.group(1)] if first else [body[0]]) + body[1:]
    text = "\n".join(part.strip() for part in parts).strip()
    return "" if _PLACEHOLDER_RE.match(text) else text


def clear_input(session: Session, row_id: str) -> None:
    """`C-u`, then the input line must read empty; otherwise BLOCKED."""
    screen.send_keys(session.name, "C-u")
    time.sleep(0.3)
    text = input_text(screen.capture_pane(session.name))
    if text is None:
        raise Blocked(f"row {row_id}: {session.name} shows no input line after C-u")
    if text:
        raise Blocked(f"row {row_id}: {session.name}'s input line still holds {text[:160]!r} "
                      "after C-u")


def newest_prompt_text(records: list[dict]) -> str | None:
    """The newest prompt record's text: a non-meta `user` record with string
    content that is not a tag the client writes (`<command-name>`,
    `<local-command-stdout>`, `<task-notification>`), or a `system` record
    carrying `promptSubmitEnding` (a prompt blocked at UserPromptSubmit)."""
    for record in reversed(records):
        if record.get("type") == "user" and not record.get("isMeta"):
            content = (record.get("message") or {}).get("content")
            if isinstance(content, str) and not content.lstrip().startswith("<"):
                return content
        elif record.get("type") == "system" and isinstance(record.get("promptSubmitEnding"), dict):
            return str(record.get("content") or "")
    return None


def is_row_prompt(text: str | None, row_id: str) -> bool:
    """Whether a prompt record's text is this row's prompt. A blocked prompt's
    system record carries it after "Original prompt: "."""
    if text is None:
        return False
    marker = MARKER.format(row=row_id).strip()
    return text.startswith(marker) or text.split("Original prompt: ", 1)[-1].startswith(marker)


def require_prompt_record(transcript: Path, row_id: str, wait: float | None = None) -> None:
    """BLOCKED unless the transcript's newest prompt record is this row's."""
    deadline = time.time() + (RECORD_WAIT if wait is None else wait)
    while True:
        text = newest_prompt_text(segments.load_jsonl(transcript))
        if is_row_prompt(text, row_id):
            return
        if time.time() >= deadline:
            seen = "none" if text is None else repr(text[:160])
            raise Blocked(f"row {row_id}: the transcript's newest prompt record is not this "
                          f"row's (newest: {seen})")
        time.sleep(0.5)


def send_step(session: Session, row: dict, step: dict, log: screen.AnswerLog,
              transcript: Path) -> str:
    """Send one step: clear the input, type it, wait, check its record."""
    if step["kind"] == "wait":
        time.sleep(float(step["seconds"]))
        return "waited"
    clear_input(session, row["id"])
    if step["kind"] == "model":
        return model_picker.switch(session, row["id"], step["model"], log, transcript)
    if MODEL_ARG_RE.match(step["text"]):
        raise Blocked(f"row {row['id']}: refusing to type {step['text']!r}: /model with a name "
                      "saves the global default model; use a `model` step (the picker)")
    screen.type_line(session.name, step["text"])
    done = screen.wait_idle(session, row["id"], PROMPT_TIMEOUT, log)
    if not done:
        screen.send_keys(session.name, "Escape")
    if step["kind"] == "prompt":
        require_prompt_record(transcript, row["id"])
    return "done" if done else "timeout"


def exit_session(session: Session, wait: float | None = None) -> None:
    """`/exit`; a session still alive after `wait` seconds is BLOCKED."""
    wait = EXIT_WAIT if wait is None else wait
    clear_input(session, "/exit")
    screen.type_line(session.name, "/exit")
    deadline = time.time() + wait
    while proc.session_pids([session.session_id]):
        if time.time() >= deadline:
            raise Blocked(f"{session.name} is still alive {wait:.0f} s after /exit")
        time.sleep(0.5)


def settings_digest(path: Path) -> str:
    try:
        return hashlib.sha256(path.read_bytes()).hexdigest()
    except FileNotFoundError:
        return "absent"


class SettingsGuard:
    """The sha256 of the operator's `~/.claude/settings.json` at the start;
    `check` raises BLOCKED if it changed."""

    def __init__(self, path: Path | None = None) -> None:
        self.path = path or Path.home() / ".claude" / "settings.json"
        self.start = settings_digest(self.path)

    def check(self) -> None:
        now = settings_digest(self.path)
        if now != self.start:
            raise Blocked(f"{self.path} changed during the run (sha256 {self.start[:12]} -> "
                          f"{now[:12]}): a step wrote the operator's global settings")
