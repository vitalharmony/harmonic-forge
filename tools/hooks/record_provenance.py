#!/usr/bin/env python3
"""PostToolUse / PostToolUseFailure (Bash): the provenance step's rows
(harmonic-forge#1293, R1 narrowed and relocated, operator decision 26).

One `allowed-provenance` or `would-refuse` row per publish a call
`tools/precheck/provenance.py` positively classifies as a body publisher
makes, and nothing otherwise. Each row is keyed (session, tool_use_id, publish
ordinal) through a first-wins `os.link` marker beside the gate's call files,
as `decision_row.write_call` writes a receipt: a repeated delivery of the same
tool use writes nothing new, and a command that publishes twice (two
publishers, or `l1_post --kind ae-and-sweep`) writes two rows (epoch-3
survivors 7 and 8). `decisions.jsonl` is never scanned. A store that rejects
the append is a residual: a hook can do no more. A row carries the run's
status and exit itself: `exit` 0 on PostToolUse, or on PostToolUseFailure the
strict `Exit code N` first line of the harness's `error`, else null
(`record_precheck_outcome.exit_code`). A would-refuse's values and claims go
to the provenance shadow store, never the decision log.

Its own handler, not the #1448 recorder (pitch change 3), so the recorder's
`ran-ok`/`ran-failed` row never waits on this step's run time.
`PROVENANCE_DEADLINE_S` stays under this handler's `timeout` in
`.claude/settings.json` and `tools/lane/lane_hooks.json`, so a cold index saves
its progress (`IndexWarming`) before the hook is killed. Operator ruling Q7:
`main()` starts `hook_watchdog.Watchdog` first, at `WATCHDOG_S`, below that
timeout; on firing it writes one `deadline` would-refuse row (best effort) and
prints nothing, since this hook never denies.

It runs after the call, so it can never block: a fault anywhere is a
`would-refuse` row with reason `fault`, a failure to record is swallowed,
nothing is printed, and the exit is always 0.
"""
from __future__ import annotations

import contextlib
import json
import os
import sys
import tempfile
import time
from pathlib import Path

HERE = Path(__file__).resolve().parent
#: The step's time budget, under this handler's 10-second hook timeout.
PROVENANCE_DEADLINE_S = 3.0
#: Operator ruling Q7: the watchdog fires here, below the 10-second timeout.
WATCHDOG_S = 8.0


def _str(value: object) -> str | None:
    return value if isinstance(value, str) and value else None


def _path() -> None:
    for extra in (HERE, HERE.parent / "precheck"):
        if str(extra) not in sys.path:
            sys.path.insert(0, str(extra))


def _first(store: Path, sid: str, tuid: str | None, ordinal: int) -> bool:
    """Whether this delivery owns the row for (session, tool_use_id, publish
    ordinal): a temp file `os.link`ed to the marker, so the kernel makes the
    first delivery win and a later one gets EEXIST. With no tool_use_id there
    is no key and the row is written; a marker the store cannot write never
    withholds the row."""
    import decision_row  # noqa: PLC0415
    path = decision_row.call_path(store, decision_row.digest(sid), decision_row.digest(tuid))
    if path is None:
        return True
    marker = path.with_name(f"{path.name[: -len('.json')]}.provenance-{ordinal}.json")
    tmp = None
    try:
        path.parent.mkdir(parents=True, exist_ok=True)
        fd, tmp = tempfile.mkstemp(dir=path.parent, prefix=".call.")
        os.close(fd)
        os.link(tmp, marker)
    except FileExistsError:
        return False
    except OSError:
        return True
    finally:
        if tmp is not None:
            with contextlib.suppress(OSError):
                os.unlink(tmp)
    return True


def _write(sid: str, tuid: str | None, rows: list[dict]) -> bool:
    """Append each row whose (session, tool_use_id, ordinal) marker is new.
    Returns whether ordinal 0's marker was new: a repeated delivery appends
    no shadow record either (pass-2 survivor 6)."""
    import decision_row  # noqa: PLC0415
    import gate_receipt  # noqa: PLC0415
    store = gate_receipt.store_dir()
    new = False
    for ordinal, data in enumerate(rows):
        if _first(store, sid, tuid, ordinal):
            decision_row.append(store / "decisions.jsonl", data)
            new = new or ordinal == 0
    return new


def _deadline_row(payload: object, state: dict) -> None:
    """The watchdog's row (Q7): one `deadline` would-refuse for a call the
    step had begun to classify. Best effort, prints nothing."""
    if not state.get("armed") or not isinstance(payload, dict):
        return
    _path()
    import decision_row  # noqa: PLC0415
    sid, tuid, fields = state["sid"], state["tuid"], state["fields"]
    _write(sid, tuid, [decision_row.row("would-refuse", reason="deadline", **fields)])


def record(payload: dict, watchdog=None, state: dict | None = None) -> None:  # noqa: ANN001
    """The provenance step for one finished Bash call. Never raises.
    `watchdog`: rows are written through its `emit`, so its own row and
    these are never both written."""
    state = state if state is not None else {}
    with contextlib.suppress(Exception):
        _path()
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
        calls: list = []
        first = None
        shadow = None
        try:
            import provenance  # noqa: PLC0415
            if provenance.names_publisher(command):
                state.update(armed=True, sid=sid, tuid=tuid, fields=dict(fields))
            # Operator ruling Q19: stale per-session indexes are pruned here,
            # before `decide`, so a session resumed past the TTL rebuilds; after
            # arming, so a watchdog firing mid-prune still writes its row.
            with contextlib.suppress(Exception):
                provenance.prune_indexes()
            outcome, why, found = provenance.decide(
                command, sid, str(payload.get("cwd") or os.getcwd()), _str(payload.get("transcript_path")),
                _str(payload.get("agent_id")), tuid)
            if outcome is None:
                state["armed"] = False
                return
            first = found.call if found is not None else None
            calls = provenance.publishes(command)
            if found is not None and found.pending is not None:
                try:
                    outcome, why, found = provenance.shadow_check(found.pending, deadline)
                except Exception:  # noqa: BLE001 - recorded, never raised
                    outcome, why, found = provenance.WOULD_REFUSE, "fault", None
            if outcome == provenance.WOULD_REFUSE and found is not None:
                shadow = found
        except Exception:  # noqa: BLE001 - recorded, never raised
            outcome, why = "would-refuse", "fault"
        rows = [decision_row.row(outcome, reason=why, tool=c.name, mode=c.mode, **fields) for c in calls] \
            or [decision_row.row(outcome, reason=why, tool=getattr(first, "name", None),
                                 mode=getattr(first, "mode", None), **fields)]
        # Pass-2 survivor 6: the shadow record follows the rows, in the same
        # emit, and only when ordinal 0's row was new, so it can never turn a
        # row into `fault`; a failure after the rows is swallowed above.
        write = lambda: (_write(sid, tuid, rows) and shadow is not None  # noqa: E731
                         and provenance.record_shadow(sid, shadow, tuid))
        if watchdog is None:
            write()
        else:
            watchdog.emit(write)


def main() -> None:
    box: dict = {}
    state: dict = {}
    watchdog = None

    def on_timeout() -> None:
        with contextlib.suppress(BaseException):  # never the watchdog's PreToolUse deny
            _deadline_row(box.get("payload"), state)

    with contextlib.suppress(Exception):
        import hook_watchdog  # noqa: PLC0415
        watchdog = hook_watchdog.Watchdog(WATCHDOG_S, on_timeout).start()
    try:
        box["payload"] = json.load(sys.stdin)
        record(box["payload"], watchdog, state)
    except Exception:  # noqa: BLE001 -- never affects the session
        pass
    finally:
        if watchdog is not None:
            watchdog.cancel()


if __name__ == "__main__":
    main()
