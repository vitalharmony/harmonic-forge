#!/usr/bin/env python3
"""PostToolUse / PostToolUseFailure (Bash): the provenance step's row
(harmonic-forge#1293, R1 narrowed and relocated, operator decision 26).

One `allowed-provenance` or `would-refuse` row for a call
`tools/precheck/provenance.py` positively classifies as a body publisher, and
nothing otherwise. The row carries the run's status and exit itself: `exit` 0
on PostToolUse, or on PostToolUseFailure the strict `Exit code N` first line of
the harness's `error`, else null (`record_precheck_outcome.exit_code`). A
would-refuse's values and claims go to the provenance shadow store, never the
decision log.

Its own handler, not the #1448 recorder (pitch change 3), so the recorder's
`ran-ok`/`ran-failed` row never waits on this step's run time.
`PROVENANCE_DEADLINE_S` stays under this handler's `timeout` in
`.claude/settings.json` and `tools/lane/lane_hooks.json`, so a cold index saves
its progress (`IndexWarming`) before the hook is killed.

It runs after the call, so it can never block: a fault anywhere is a
`would-refuse` row with reason `fault`, a failure to record is swallowed,
nothing is printed, and the exit is always 0.
"""
from __future__ import annotations

import contextlib
import json
import os
import sys
import time
from pathlib import Path

HERE = Path(__file__).resolve().parent
#: The step's time budget, under this handler's 10-second hook timeout.
PROVENANCE_DEADLINE_S = 3.0


def _str(value: object) -> str | None:
    return value if isinstance(value, str) and value else None


def record(payload: dict) -> None:
    """The provenance step for one finished Bash call. Never raises."""
    with contextlib.suppress(Exception):
        for extra in (HERE, HERE.parent / "precheck"):
            if str(extra) not in sys.path:
                sys.path.insert(0, str(extra))
        if payload.get("tool_name") != "Bash":
            return
        if payload.get("hook_event_name") not in ("PostToolUse", "PostToolUseFailure"):
            return
        command = (payload.get("tool_input") or {}).get("command")
        if not isinstance(command, str) or not command.strip():
            return
        import decision_row  # noqa: PLC0415
        import gate_receipt  # noqa: PLC0415
        from record_precheck_outcome import exit_code  # noqa: PLC0415
        deadline = time.monotonic() + PROVENANCE_DEADLINE_S
        sid = str(payload.get("session_id") or "").strip() or gate_receipt.NO_SESSION
        tuid = _str(payload.get("tool_use_id"))
        failed = payload.get("hook_event_name") == "PostToolUseFailure"
        fields: dict = {"klass": "external-publish", "sid": sid, "tuid": tuid,
                        "exit": exit_code(payload) if failed else 0}
        try:
            import provenance  # noqa: PLC0415
            outcome, why, found = provenance.decide(
                command, sid, str(payload.get("cwd") or os.getcwd()), _str(payload.get("transcript_path")),
                _str(payload.get("agent_id")), tuid)
            if outcome is None:
                return
            call = found.call if found is not None else None
            fields.update(tool=call.name if call is not None else None, mode=call.mode if call is not None else None)
            if found is not None and found.pending is not None:
                try:
                    outcome, why, found = provenance.shadow_check(found.pending, deadline)
                except Exception:  # noqa: BLE001 - recorded, never raised
                    outcome, why, found = provenance.WOULD_REFUSE, "fault", None
            if outcome == provenance.WOULD_REFUSE and found is not None:
                with contextlib.suppress(Exception):
                    provenance.record_shadow(sid, found, tuid)
        except Exception:  # noqa: BLE001 - recorded, never raised
            outcome, why = "would-refuse", "fault"
        decision_row.append(gate_receipt.store_dir() / "decisions.jsonl",
                            decision_row.row(outcome, reason=why, **fields))


def main() -> None:
    try:
        record(json.load(sys.stdin))
    except Exception:  # noqa: BLE001 -- never affects the session
        pass


if __name__ == "__main__":
    main()
