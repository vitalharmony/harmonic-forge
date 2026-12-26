#!/usr/bin/env python3
"""`SessionStart` wake-up for the belt-and-suspenders protocol (harmonic-forge#518 AC7).

WHAT THIS DOES, AND WHAT IT DELIBERATELY DOES NOT
----------------------------------------------------
It tells a lane session, at start and again after a compaction, which lane it is
and that `/belt-and-suspenders` exists. **It does not arm anything.**

That is an operator decision, stated plainly: auto-arming would make every
session start begin polling and spending, including throwaway sessions. Only the
wake-up is automatic. If this file ever grows a `Monitor(` call or a cron
create, that decision has been reversed by accident.

WHY IT IS A SECOND HOOK RATHER THAN MORE OF `compaction_marker.py`
--------------------------------------------------------------------
They fire on different matchers and answer different questions.
`compaction_marker.py` runs on `SessionStart` with `matcher: "compact"` and its
payload is *situational recovery* — what was lost, what to re-read. This runs on
every session start and its payload is *capability* — what this lane can arm.

The post-compaction case needs both, so `compaction_marker.build_context()`
carries one wake-up line as well. Two hooks, one line of overlap, rather than
one hook doing two jobs on two matchers.

Lane resolution is imported from `compaction_marker`, never re-implemented — a
second copy would drift, and the failure it drifts into is documented there: a
Lane 2 session told "You are LANE=1", which stopped and asked the operator
whether it was Lane 1. Twice.

WHICH SESSIONSTART SOURCES THIS MATCHES, AND WHY (harmonic-forge#560)
-----------------------------------------------------------------------
`startup|resume|clear|fork`. This is the settled answer to #560's two candidate
mechanisms, and the next person changing this string should know which one they
are working against:

**BOTH mechanisms are live, and the first draft of this note recorded only the
first one — wrongly.** Read the CLI itself (2.1.267) rather than inferring:

  * `clear` IS a distinct `SessionStart` source, so a `startup|resume` matcher
    never fired on it. That is mechanism 1, and adding `clear` fixes it.
  * AND `/clear` discards an injection that already happened. `clearConversation`
    releases the deferred startup hooks, then empties the message list. So
    `lane<N> /clear` — which is `claude /clear`, an ordinary `startup` session
    followed by the command — DID fire at `startup` and DID have its injection
    wiped. That is mechanism 2, and it is why the matcher change is necessary
    rather than merely tidy: the re-fire on `clear` is the only injection that
    survives, because `clearConversation` sets the cleared conversation's
    messages FROM the clear-source hook results.

Getting this backwards matters for the next person: "mechanism 1 only" implies
`/clear` preserves injections, which is exactly the belief that makes dropping
`clear` from the matcher look safe.

The full source vocabulary is `startup`, `resume`, `clear`, `compact`, `fork`.
`fork` is included here for the same reason `clear` is: it starts a session that
needs to know its lane, and excluding it would rebuild this exact bug for a
different launch path. `compact` is deliberately EXCLUDED — it has its own
entry running `compaction_marker.py`, whose `build_context()` already carries a
wake-up line, and matching it here would inject twice.

The cost of the gap is measured, not hypothetical. A fresh Lane 1 session
started this way opened by asserting "no LANE is set in this session, so I'm not
operating as Lane 1/2/3" — with `LANE=1` set in its environment — and then
compounded it by inventing a trigger phrase for itself.
"""

from __future__ import annotations

import fcntl
import json
import os
import sys
from datetime import datetime, timezone
from pathlib import Path

sys.path.insert(0, str(Path(__file__).parent))

from compaction_marker import resolve_lane  # noqa: E402

#: What each lane's belt is for, in one line. Not the protocol — the skill holds
#: that. This is only enough for a session to know the capability exists and
#: whether it is the right one to reach for.
_ROLE_LINE = {
    "1": "review, handoff, AE-and-sweep; merge and close after a PASS you re-verified live",
    "2": "implement from handoffs; never push, merge, close, or file issues",
    "3": "derive specs and execute gates; two-stage readiness, both stages every tick",
}


def build_wakeup(lane: str, source: str) -> str | None:
    """The injected line, or `None` when there is no lane.

    **No lane means no protocols, neither one** (settled decision). A session
    with no lane is not offered the skill, because the hazard being closed is
    exactly a no-lane session — the kind that files issues and writes handoffs —
    arming Lane 1's belt and moving work it has no authority to move.
    """
    if lane not in _ROLE_LINE:
        return None
    return (
        f"You are LANE={lane} ({source}). Your role in the belt-and-suspenders "
        f"loop: {_ROLE_LINE[lane]}.\n"
        "The belt (a 5-minute Monitor) and the suspenders (a 30-minute loop) are "
        "NOT armed — run `/belt-and-suspenders` to arm them. Arming is explicit "
        "so a throwaway session does not start polling and spending."
    )


#: Every fire, appended. harmonic-forge#560's acceptance test is "ask a fresh
#: session what told it its lane" — a question whose answer is a session's
#: self-report, which is exactly the kind of evidence this platform has learned
#: not to trust. This log answers it mechanically instead, and it is what
#: separates the issue's two candidate mechanisms:
#:
#:   * a `clear` line AND a session that knows its lane -> working as intended.
#:   * a `startup` line but no `clear` line for a `lane<N> /clear` launch -> the
#:     matcher does not cover `clear`; the startup injection was wiped by
#:     `/clear` and nothing replaced it. This is the shipped defect's signature.
#:
#: Note what it is NOT: "no line at all". An earlier draft of this comment said
#: a `/clear` launch would produce no line if the matcher were wrong, which is
#: false — `lane<N> /clear` is a `startup` session plus a command, so the
#: startup fire always happens. An operator applying that rule to real data
#: would have landed on neither branch and read the log as evidence against the
#: very mechanism it was recording.
#:
#: Evidence only. Nothing reads this to make a decision, and a logging failure
#: can never stop a session from starting.
FIRE_LOG = Path.home() / ".claude" / "state" / "belt-wakeup-fires.jsonl"
FIRE_LOG_MAX = 500


def record_fire(payload: dict, lane: str | None, injected: bool,
                path: Path | None = None) -> bool:
    """Append one fire record. Returns False on any failure, never raises."""
    target = path or FIRE_LOG
    try:
        entry = {
            "at": datetime.now(timezone.utc).isoformat(),
            # The SessionStart SOURCE — "startup" | "resume" | "compact" |
            # "clear" — which is NOT `resolve_lane`'s source (that one says how
            # the LANE was determined). Conflating the two is easy and would
            # make this log answer a different question than the one asked.
            "source": payload.get("source"),
            # Without this a mid-session `/clear` is indistinguishable from a
            # `/clear` LAUNCH, and two sessions in one worktree are
            # indistinguishable from one — so the log could not answer the
            # per-session question AC1 actually asks. `compaction_marker.py`
            # reads the same field off the same event.
            "session_id": payload.get("session_id"),
            "cwd": payload.get("cwd"),
            "lane": lane,
            "injected": injected,
        }
        target.parent.mkdir(parents=True, exist_ok=True)
        # harmonic-forge#826: two SessionStart hooks can fire at once, and the
        # trim is a read-modify-write, so one exclusive lock spans the append,
        # the archive and the trim (the `lane3_audit.record` pattern). The
        # overflow is archived first and cut only when every line was written.
        with target.open("a", encoding="utf-8") as handle:
            fcntl.flock(handle.fileno(), fcntl.LOCK_EX)
            try:
                handle.write(json.dumps(entry) + "\n")
                handle.flush()
                lines = target.read_text(encoding="utf-8").splitlines(True)
                if len(lines) > FIRE_LOG_MAX:
                    dropped = lines[:-FIRE_LOG_MAX]
                    if _archive_fires(dropped) == len(dropped) or \
                            _force_trim(len(lines), FIRE_LOG_MAX, "belt-wakeup-fires", len(dropped)):
                        target.write_text("".join(lines[-FIRE_LOG_MAX:]), encoding="utf-8")
            finally:
                fcntl.flock(handle.fileno(), fcntl.LOCK_UN)
        return True
    except Exception:
        return False


def _archive_fires(lines: list[str]) -> int:
    """Archive dropped fire lines by each record's own cwd; 0 means keep them."""
    try:
        telemetry = str(Path(__file__).resolve().parent.parent / "telemetry")
        if telemetry not in sys.path:
            sys.path.insert(0, telemetry)
        import archive  # noqa: PLC0415
    except Exception:
        return 0
    records = []
    for line in lines:
        try:
            records.append(json.loads(line))
        except ValueError:
            records.append({"unparsed": line.rstrip("\n")})
    return archive.archive_by_origin("belt-wakeup-fires", records, lambda r: r.get("cwd"))


def handle(payload: dict) -> dict:
    lane, source = resolve_lane(dict(os.environ), payload.get("cwd", os.getcwd()))
    context = build_wakeup(lane, source)
    record_fire(payload, lane, context is not None)
    if context is None:
        # Silent, not an error. A no-lane session is a normal thing to be.
        return {}
    return {
        "hookSpecificOutput": {
            "hookEventName": "SessionStart",
            "additionalContext": context,
        }
    }


def _belt_off() -> bool:
    """Whether instance.toml declares belt off (harmonic-forge#2158). Any fault here
    reads as on, so a broken setting never switches this hook off."""
    try:
        sys.path.insert(0, str(Path(__file__).resolve().parent.parent / "settings"))
        import instance  # noqa: PLC0415
        return not instance.side_on("belt")
    except Exception:  # noqa: BLE001
        return False


def main() -> int:
    if _belt_off():
        sys.stdin.read()  # the caller is still writing it (harmonic-forge#2158)
        return 0
    try:
        payload = json.load(sys.stdin)
    except (json.JSONDecodeError, ValueError):
        payload = {}
    out = handle(payload)
    if out:
        print(json.dumps(out))
    return 0


def _force_trim(total: int, bound: int, source: str, dropped: int) -> bool:
    """Past the archive's hard ceiling, trim without an archive and record the
    forced loss (harmonic-forge#826); below it, keep everything."""
    try:
        telemetry = str(Path(__file__).resolve().parent.parent / "telemetry")
        if telemetry not in sys.path:
            sys.path.insert(0, telemetry)
        import archive  # noqa: PLC0415
    except Exception:
        if total <= bound * 10:
            return False
        try:  # the archive module is unavailable, so record the loss here
            state = Path(os.environ.get("XDG_STATE_HOME") or Path.home() / ".local/state")
            log = state / "harmonic-forge" / "telemetry-archive-failures.jsonl"
            log.parent.mkdir(parents=True, exist_ok=True)
            with log.open("a", encoding="utf-8") as handle:
                handle.write(json.dumps({"source": source, "forced_loss": dropped,
                                         "reason": "archive module unavailable; hard ceiling"}) + "\n")
        except Exception:
            pass
        return True
    if not archive.over_hard_ceiling(total, bound):
        return False
    archive.record_failure(source, "hard ceiling reached; trimmed without archive",
                           forced_loss=dropped)
    return True


if __name__ == "__main__":
    raise SystemExit(main())
