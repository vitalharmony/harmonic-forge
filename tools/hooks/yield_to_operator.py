#!/usr/bin/env python3
"""PostToolBatch: a lane ends its turn when operator input is waiting (harmonic-forge#2140).

A `!` or `/` command the operator types while a turn runs waits until that turn
ends. Once such input is `WAIT_SECONDS` old, this hook tells the lane, after its
next batch of tool calls, to stop at a clean point and end the turn. If the lane
runs `LIMIT` more batches with the same input waiting, the hook ends the turn
itself with `continue: false`, once per entry. Batches made only of the calls
the instruction asks for (`YIELD_TOOLS`) do not count.

PostToolBatch, not PostToolUse: it fires once per batch, and also when the
batch's only call failed. Lane sessions only; a subagent's batch (its payload
carries `agent_id`) is left alone, since ending a subagent frees no operator
input. `operator_queue.py` holds the queue reader and the saved counts. Any
failure prints nothing and exits 0.
"""
from __future__ import annotations

import json
import os
import sys
import time
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))

WAIT_SECONDS = 20
LIMIT = 5
YIELD_TOOLS = frozenset({"TaskUpdate", "ScheduleWakeup"})


def _instruction(age: float, loop: str) -> str:
    return (
        f"Operator input has been waiting {int(age)} s and can run only when this turn ends "
        "(harmonic-forge#2140). Finish only an indivisible step you have already begun, and "
        "start nothing new. Write where you stopped into the work's task entry (TaskUpdate). "
        f"Then call ScheduleWakeup with delaySeconds 60 and the prompt exactly `{loop}` (no "
        "`/loop` in front), so the work resumes by itself, and end the turn. After "
        f"{LIMIT} more batches of tool calls this hook ends the turn for you.")


def decide(payload: dict, now: float | None = None) -> dict | None:
    """The hook's JSON output, or None for nothing."""
    if not os.environ.get("LANE") or payload.get("agent_id"):
        return None
    import operator_queue  # noqa: PLC0415  (a session with no LANE reads nothing)

    now = time.time() if now is None else now
    session = payload.get("session_id") or ""
    old = operator_queue.waiting(session, payload.get("transcript_path"), now, WAIT_SECONDS)
    if not old:
        return None
    oldest = old[0]
    age = now - oldest.enqueued_at
    calls = payload.get("tool_calls") or []
    names = {c.get("tool_name") for c in calls if isinstance(c, dict)}
    try:
        ran = operator_queue.count_batch(session, oldest.id, not names or not names <= YIELD_TOOLS)
        if ran >= LIMIT:
            # Saved first: a turn is never ended for an entry that could end the next one too.
            operator_queue.ignore(session, oldest.id)
            return {"continue": False, "stopReason": (
                f"Operator input waited {int(age)} s and the lane ran {LIMIT} more batches of "
                "tool calls after being told to end its turn, so the turn was ended "
                "(harmonic-forge#2140). The unfinished work is still in the task list.")}
    except (OSError, ValueError):
        pass  # the count cannot be kept: the instruction still stands
    return {"hookSpecificOutput": {
        "hookEventName": "PostToolBatch",
        "additionalContext": _instruction(age, operator_queue.loop_prompt())}}


def main() -> int:
    try:
        payload = json.load(sys.stdin)
        output = decide(payload) if isinstance(payload, dict) else None
    except Exception:  # noqa: BLE001 - AC7: never disturb the turn on a failure
        return 0
    if output:
        print(json.dumps(output))
    return 0


if __name__ == "__main__":
    sys.exit(main())
