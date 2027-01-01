#!/usr/bin/env python3
"""Stop hook: refuse to end a turn with a handoff still owed (harmonic-forge#687).

R-0039 makes filing an issue and posting its handoff **one atomic action**.
forge#516 merged that text; nothing enforced it. The finding that produced
this hook is hrse#1919, 2026-09-17: an issue filed with a substantive body
and no handoff, by a session that had read R-0039's full text aloud minutes
earlier in order to apply its three tests. It was caught only because the
operator asked *"does 1919 have a handoff?"*

So the rule was present, correctly worded, recently read and consciously
applied -- and the split still happened, because the tooling made the
incomplete state indistinguishable from the complete one. That is the
argument `block_missing_preclose_inspection.py` already states for this
repo, verbatim:

> Every other closure-adjacent rule that has actually held under pressure
> in this repo (auto-close keyword syntax, Lane 1/2 status claims, AE
> self-post, the data-migration close gate this hook is modeled on) is
> enforced by a PreToolUse hook that blocks the Bash call outright.

A handoff is not closure-adjacent, so this is a **Stop** hook rather than
a PreToolUse one -- the obligation is not attached to any single later
command, it is attached to the turn ending. That shape follows HRSE2's
`scripts/enforce_sprint_plan_summary.py`.

## Positive signal only -- AC6 is satisfied by construction

The obligation exists **only because `gh_issue.py` wrote it**. An issue
created by `gh api`, the web UI, or any other route leaves no record and
therefore cannot block anything.

That direction is not a convenience. `block_missing_preclose_inspection.py`
was corrected into it after two implementations gated on the *absence* of a
signal, and its docstring says what that cost:

> The only escape was applying `preclose-inspected`, which falsely asserts
> a review that never ran and corrodes the one signal the hook depends on.
> **A gate whose escape hatch is a lie is worse than no gate.**

The same reasoning is why this hook's exception route (`--handoff-exception`
on `gh_issue.py`) writes its reason to the **issue** and not to local state:
taking the escape hatch leaves a durable public record instead of a private
claim, so using it honestly costs the same as using it dishonestly.

## Why the message names all three discharge routes

The block stands until the handoff posts, and `l1_post.py` validates
handoff shape and is right to. A session that gets its handoff rejected
would otherwise be stuck retrying against a validator that keeps saying no,
with the escape hatch available but unmentioned at the one moment it is
needed. AC1 requires the `l1-post` command; naming the other two routes as
well is treating that as a floor, not a ceiling.

## A turn that ends with a question may end (harmonic-forge#1031)

R-0039's atomicity yields to "ask, then stop": a session that needs the
operator's answer before it can write the handoff must be able to ask. The
detector is `turn_question.asks_a_question`, shared with
`block_batch_stop.py`, so a `DECISIONS NEEDED` section reading "None" still
blocks here exactly as it does there.

## It cannot wedge a session

`stop_hook_active` is honoured first: this hook's condition IS clearable
within the turn (post the handoff, claim the exception), but a session that
somehow cannot clear it must still be able to end. Beyond that, every
failure path returns "allow" silently -- an unreadable store, a missing
session id, a malformed payload. Missing a stop is recoverable; wedging a
session into never ending its turn is not.
"""
from __future__ import annotations

import json
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))

import handoff_owed
import operator_queue
from handoff_owed import EXCEPTIONS, clear_command, discharge_command, outstanding
from turn_question import asks_a_question, last_assistant_text
import refusal_record


def _describe(entry: dict) -> str:
    repo = str(entry.get("repo") or "")
    issue = entry.get("issue")
    url = str(entry.get("url") or "")
    head = f"{repo}#{issue}" + (f" — {url}" if url else "")
    try:
        command = discharge_command(repo, int(issue), entry.get("route"))
    except (TypeError, ValueError):
        return f"  - {head}"
    return f"  - {head}\n      {command}"


def decide(payload: dict) -> tuple[str, str]:
    """`("allow", "")` or `("block", reason)`."""
    key = payload.get("session_id") or ""
    if not key:
        # No key means no way to attribute an obligation to this turn.
        # Blocking on someone else's record is the one outcome worse than
        # missing this one.
        return "allow", ""
    owed = [e for e in outstanding(key) if e.get("repo") and e.get("issue")]
    if not owed:
        return "allow", ""
    # AC2 (harmonic-forge#1031): a turn that ends with a genuine question is
    # allowed to end, using block_batch_stop's detector (shared via
    # turn_question so the two cannot drift). Unreadable text keeps the
    # block: unlike block_batch_stop's, this obligation is clearable within
    # the turn, and stop_hook_active still guarantees the session can end.
    transcript = payload.get("transcript_path") or ""
    if asks_a_question(last_assistant_text(transcript or None, payload)):
        return "allow", ""
    plural = "issue" if len(owed) == 1 else "issues"
    listing = "\n".join(_describe(e) for e in owed)
    # harmonic-forge#1382 C2: a parking filing's obligation is discharged by
    # its deferral, never by a handoff (R-0404 refuses one) or an exception.
    kinds = {e["route"].get("kind") for e in owed if isinstance(e.get("route"), dict)}
    deferral_note = ""
    if "deferral" in kinds:
        deferral_note += (
            "\n\nFor a deferred parking-milestone issue the command shown is the R-0352 "
            "deferral retry (gh_issue.py --defer-existing): it posts the deferral "
            "comment, or finds one already posted, and clears the obligation.")
    # harmonic-forge#1749: a parked-with-handoff filing owes its handoff, with
    # the filing's reason already in the command as its R-0404 --milestone-ack.
    if "parked-handoff" in kinds:
        deferral_note += (
            "\n\nFor a parked-with-handoff issue (a future release, "
            "harmonic-forge#1749) the command shown is the handoff post with the "
            "filing's reason already filled in as --milestone-ack.")
    if kinds & {"deferral", "parked-handoff"}:
        deferral_note += " Route 2 below does not apply to a parking issue."
    return "block", (
        f"You filed {len(owed)} {plural} this turn and have not posted a "
        f"handoff for {'it' if len(owed) == 1 else 'them'}.\n\n"
        f"R-0039: filing an issue and posting its handoff are ONE action. "
        f"An un-handoffable issue is a failed filing-bar test — the split "
        f"state you are in now is not a partial success, it is the failure "
        f"mode the rule names.\n\n"
        f"Owed:\n{listing}{deferral_note}\n\n"
        f"Three ways to discharge this, and only these:\n"
        f"  1. Run the command shown above (the handoff, with its --milestone-ack "
        f"for a parked issue, or for a deferred parking issue the deferral retry).\n"
        f"  2. If R-0039's filing bar genuinely exempts it, re-run with "
        f"`--handoff-exception <{'|'.join(EXCEPTIONS)}> "
        f"--handoff-exception-reason \"<why>\"`, "
        f"adding `--blocked-by OWNER/REPO#N` for blocked-on-prerequisite "
        f"(harmonic-forge#1381). The reason is posted to the issue, not kept "
        f"locally. For an issue whose handoff waits on the operator's "
        f"`UI <KEY>` line, run `gh_issue.py --repo R --defer-existing N "
        f"--handoff-exception awaiting-ui-grant --handoff-exception-reason "
        f"\"**UI change:** <the draft handoff's UI-change text>\"` (the reason "
        f"must carry that line, not `none`); recording the grant makes the "
        f"handoff owed again.\n"
        f"  3. If no session owes it (the issue is closed, already has a "
        f"handoff, or predates the record), the record is stale; clear it "
        f"with the checked command, which refuses a genuine record:\n"
        f"      {clear_command()}\n"
        f"     If the issue cannot be read at all, only with the operator's "
        f"quoted say-so:\n"
        f"      {handoff_owed.clear_unreadable_command()}\n\n"
        f"Do not end the turn by explaining that the handoff is coming next."
    )


def main() -> int:
    try:
        payload = json.load(sys.stdin)
    except Exception:
        return 0
    # Claude Code's documented recursion guard, honoured before anything else.
    if not isinstance(payload, dict) or payload.get("stop_hook_active"):
        return 0
    try:
        verdict, reason = decide(payload)
    except Exception:
        return 0
    # harmonic-forge#2140: waiting operator input lets a lane's turn end.
    if verdict == "block" and not operator_queue.yielding(payload):
        refusal_record.emit("enforce_handoff_owed", payload, {"decision": "block", "reason": reason})
    return 0


if __name__ == "__main__":
    sys.exit(main())
