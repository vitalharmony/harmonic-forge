#!/usr/bin/env python3
"""PreToolUse (Bash): a lane never waits for a heavy slot in the foreground (harmonic-forge#2140).

`SLOT_TASKS` queue for the machine's heavy slot (`tools/lane/heavy_slot.py`), for
minutes at a time. Run in the foreground, the wait holds the turn, and no hook
runs inside it, so operator input cannot get in. This hook refuses those four
`mise run` tasks in a lane session unless the call sets `run_in_background`.

The list is closed: a spelling it does not read (a task reached through a script,
an alias or a variable) is allowed, as is a command the shell parser cannot
read. `--help` is allowed, and so is a subagent's call (its payload carries
`agent_id`), which does not hold the operator's turn. The wiring carries
`onFailure: "block"`, so a crash refuses.
"""
from __future__ import annotations

import json
import os
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))

SLOT_TASKS = frozenset({"check", "kill-check", "l1-post", "lane3-begin"})
#: mise options, before or after `run`, whose value is the next word.
_VALUE_OPTIONS = frozenset({"-C", "--cd", "-E", "--env", "-j", "--jobs", "-o", "--output",
                            "-s", "--shell", "-t", "--tool", "--at", "--tag", "--retry",
                            "--shard", "--timeout", "--lock-timeout"})


def _slot_task(argv: list[str]) -> str | None:
    """The heavy-slot task this simple command runs through mise, or None.
    `mise run a ::: b` runs both tasks, so each is read."""
    if not argv or Path(argv[0]).name != "mise" or "--help" in argv:
        return None
    verb = False
    at_task = True
    skip = False
    for word in argv[1:]:
        if skip:
            skip = False
        elif word == ":::":
            at_task = True
        elif not at_task:
            continue
        elif word in _VALUE_OPTIONS:
            skip = True
        elif word.startswith("-"):
            continue
        elif not verb:
            if word not in ("run", "r"):
                return None
            verb = True
        elif word in SLOT_TASKS:
            return word
        else:
            at_task = False
    return None


def denied_task(payload: dict) -> str | None:
    """The task to refuse, or None to allow."""
    if not os.environ.get("LANE") or payload.get("agent_id"):
        return None
    tool_input = payload.get("tool_input")
    if payload.get("tool_name") != "Bash" or not isinstance(tool_input, dict):
        return None
    if tool_input.get("run_in_background") is True:
        return None
    from shell_parse import strict_segments, strip_invocation_prefix

    try:
        segments = strict_segments(str(tool_input.get("command") or ""))
    except ValueError:
        return None
    for segment in segments:
        task = _slot_task(strip_invocation_prefix(segment))
        if task:
            return task
    return None


def main() -> int:
    try:
        payload = json.load(sys.stdin)
    except ValueError:
        return 0
    task = denied_task(payload) if isinstance(payload, dict) else None
    if task:
        import refusal_record  # at the refusal: this guard loads only the standard library
        refusal_record.emit("deny_foreground_slot", payload, {"hookSpecificOutput": {
            "hookEventName": "PreToolUse", "permissionDecision": "deny",
            "permissionDecisionReason": (
                f"`mise run {task}` waits for the machine's heavy slot, and a foreground wait "
                "holds the turn so operator input cannot run (harmonic-forge#2140, R-0444). "
                "Make the same Bash call with run_in_background: true and act on its "
                "completion notice.")}})
    return 0


if __name__ == "__main__":
    sys.exit(main())
