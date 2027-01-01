#!/usr/bin/env python3
"""PreToolUse(Bash) entry for the command lint (harmonic-forge#1292).

Thin: reads the hook payload, calls `tools/precheck/lint.py`'s `decide`, and
prints a deny when it returns a reason. The seven rules and the lint log live
in lint.py; a lint that cannot load, or that faults, fails open (a parse
failure is already an allow there, decision 5).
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
    try:
        import lint
        reason = lint.decide(payload)
    except Exception:  # fail open: a lint fault never blocks a call
        reason = None
    if reason:
        import refusal_record  # at the refusal: this guard loads only the standard library
        refusal_record.emit("precheck_lint", payload, {"hookSpecificOutput": {
            "hookEventName": "PreToolUse",
            "permissionDecision": "deny",
            "permissionDecisionReason": reason}})
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
