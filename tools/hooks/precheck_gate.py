#!/usr/bin/env python3
"""PreToolUse(Bash) entry for the precheck gate (harmonic-forge#1291).

Thin: reads the hook payload, calls `tools/precheck/gate.py`'s `decide`, and
prints a deny when it returns a reason. For a `Rewrite` (harmonic-forge#1452)
it prints the precheck command as `updatedInput` with a note, and never a
permission decision, so permissions judge the rewritten command. The decision
and the decision log live in gate.py; a gate that cannot load fails open
(harmonic-forge#1291 sticky-wicket PATCH).
"""
from __future__ import annotations

import json
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "precheck"))


def main() -> int:
    try:
        payload = json.loads(sys.stdin.buffer.read().decode("utf-8"))
    except Exception:  # an unreadable payload decides nothing
        return 0
    output: dict | None = None
    try:
        import gate
        found = gate.decide(payload, rewrite=True)
        if isinstance(found, gate.Rewrite):
            output = {"updatedInput": {**payload["tool_input"], "command": found.command},
                      "additionalContext": found.note}
        elif found:
            output = {"permissionDecision": "deny", "permissionDecisionReason": found}
    except Exception:  # fail open: every gated tool's own consume() still refuses
        output = None
    if output:
        import refusal_record  # at the refusal: this guard loads only the standard library
        refusal_record.emit("precheck_gate", payload, {"hookSpecificOutput": {"hookEventName": "PreToolUse", **output}})
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
