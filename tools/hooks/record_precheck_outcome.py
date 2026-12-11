#!/usr/bin/env python3
"""PostToolUse / PostToolUseFailure (Bash): the outcome row for a call the
precheck gate decided on (harmonic-forge#1448 AC1).

Joins the run to the gate's row by the hashed `tool_use_id` and session (never
by fingerprint: the fingerprint hashes live state, which a push or rebase
moves), read from the gate's per-call files (`.receipt.json` first), which are deleted once joined
(stale ones are pruned after 24 hours). No gate row with that tuid in that session -> no row, so only calls
the gate decided on are recorded. The row copies tool, mode, class and fp from
the gate row and adds `ran-ok` (exit 0: PostToolUse fires only on success and
its tool_response has no exit field) or `ran-failed` (exit from a strict
`Exit code N` first line of the harness's `error`, else null; stderr is never
read). Never an argv token.

After that row, the provenance step (harmonic-forge#1293, R1 narrowed and
relocated) measures the call: one `allowed-provenance` or `would-refuse` row,
its `exit` the run's, with a would-refuse's values and claims in the
provenance shadow store. It runs here, after the tool ran, because this hook
can never block: a slow or failing measurement is never a deny. It runs after
the run row, so a measurement killed by the hook timeout never loses that row.

A recorder fault never affects the session (record_failed_command.py's AC6
rule): the whole body is inside `except Exception: pass`, nothing is printed,
and the exit is always 0.
"""
from __future__ import annotations

import contextlib
import json
import os
import re
import sys
import time
from pathlib import Path

EXIT_LINE = re.compile(r"^Exit code (-?\d+)$")
#: The gate's per-call decisions a post-run row may join to.
GATE_OUTCOMES = ("precheck", "allowed-receipt", "allowed-override", "refused",
                 "guarded-elsewhere", "error")
#: The provenance step's time budget, inside this hook's own timeout.
PROVENANCE_DEADLINE_S = 3.0


def exit_code(payload: dict) -> int | None:
    error = payload.get("error")
    if not isinstance(error, str):
        return None
    found = EXIT_LINE.match(error.split("\n", 1)[0].strip())
    return int(found.group(1)) if found else None


def _valid(data: dict | None, session: str, tuid: str) -> bool:
    # harmonic-forge#1460: a non-string fp would raise in decision_row.row's
    # `fp[:12]` and lose the run's row; reject it so gate_row falls back.
    return isinstance(data, dict) and data.get("tuid") == tuid and data.get("session") == session \
        and data.get("outcome") in GATE_OUTCOMES \
        and (data.get("fp") is None or isinstance(data.get("fp"), str))


def gate_row(store: Path, session: str, tuid: str) -> dict | None:
    """The gate row this run joins to, never found by scanning the shared log.
    A valid `<s>-<t>.receipt.json` (the first allowed-receipt, kept by the gate's
    link) wins; a missing or invalid one falls back to `<s>-<t>.json`. Both
    are read through `decision_row.read_call`'s guards (lstat S_ISREG, size cap,
    O_NONBLOCK|O_NOFOLLOW), so a planted FIFO or symlink never blocks."""
    import decision_row  # noqa: PLC0415
    path = decision_row.call_path(store, session, tuid)
    if path is None:
        return None
    for candidate in (decision_row.receipt_path(path), path):
        data = decision_row.read_call(candidate)
        if _valid(data, session, tuid):
            return data
    return None


def record(payload: dict) -> None:
    here = Path(__file__).resolve().parent
    sys.path.insert(0, str(here.parent / "precheck"))
    if payload.get("tool_name") != "Bash":
        return
    if payload.get("hook_event_name") not in ("PostToolUse", "PostToolUseFailure"):
        return
    try:
        _record_run(payload)
    finally:
        record_provenance(payload)


def _str(value: object) -> str | None:
    return value if isinstance(value, str) and value else None


def record_provenance(payload: dict) -> None:
    """The provenance step (harmonic-forge#1293): one row for a call it
    positively classifies as a body publisher, and nothing otherwise. Never
    raises: an error anywhere is a `would-refuse` row with reason `fault`, and
    a failure to record is swallowed."""
    with contextlib.suppress(Exception):
        import decision_row  # noqa: PLC0415
        import gate_receipt  # noqa: PLC0415
        command = (payload.get("tool_input") or {}).get("command")
        if not isinstance(command, str) or not command.strip():
            return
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


def _record_run(payload: dict) -> None:
    import decision_row  # noqa: PLC0415
    import gate_receipt  # noqa: PLC0415
    event = payload.get("hook_event_name")
    raw_tuid = payload.get("tool_use_id")
    if not isinstance(raw_tuid, str) or not raw_tuid:
        return
    sid = str(payload.get("session_id") or "").strip() or gate_receipt.NO_SESSION
    session, tuid = decision_row.digest(sid), decision_row.digest(raw_tuid)
    store = gate_receipt.store_dir()
    joined = gate_row(store, session, tuid)
    if joined is None:
        return
    failed = event == "PostToolUseFailure"
    decision_row.append(store / "decisions.jsonl", decision_row.row(
        "ran-failed" if failed else "ran-ok", tool=joined.get("tool"), mode=joined.get("mode"),
        klass=joined.get("class"), fp=joined.get("fp"), sid=session, tuid=tuid,
        exit=exit_code(payload) if failed else 0, hashed=True))
    path = decision_row.call_path(store, session, tuid)
    with contextlib.suppress(OSError):
        decision_row.receipt_path(path).unlink()
    with contextlib.suppress(OSError):
        path.unlink()
    decision_row.prune_calls(store)


def main() -> None:
    try:
        record(json.load(sys.stdin))
    except Exception:  # noqa: BLE001 -- AC6: a recorder fault never affects the session
        pass


if __name__ == "__main__":
    main()
