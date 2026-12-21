#!/usr/bin/env python3
"""PreToolUse hook: the sole, full-time gate for `gh issue close`/`gh pr
merge` (harmonic-forge#336, reforged after Lane 3's live gate FAIL).

`~/.claude/settings.json`'s `permissions.ask` no longer lists either
command class -- this hook decides both on every invocation, not just ones
covered by a live BATCH authorization. See `batch_auth.decide()`'s
docstring for the full rationale and the fail-toward-ask contract this
hook depends on absolutely: a silent exit here now means "not my command
class," never "I looked and it's fine."

Emits `allow` on a live, matching BATCH authorization; `ask` (explicitly,
never silently) on a covered command with no matching authorization, an
expired one, or anything this hook can't confidently classify; stays
silent only when the command isn't `gh issue close`/`gh pr merge` at all.

harmonic-forge#1663 (operator D90, D93): `main` arms
`manifest_overlay.refuse_reads` first, so nothing this process runs may read an
app repo's overlay. A refused read is a BaseException, which `batch_auth.decide`'s
fail-toward-ask `except Exception` does not catch; `main` catches it and emits
`ask`, never a silent non-zero exit (that would leave the call to the session's
permission mode). An overlay module that cannot be imported, or whose arming
call fails, also asks on a covered command.

harmonic-forge#2017 (operator Q20): in a Codex session this hook refuses where
it would ask. Codex continues a tool call on a PreToolUse `ask` ("parsed but not
supported yet"), so an ask there is no prompt at all; it honors `deny`. Every
`ask` becomes a `deny` carrying the same reason plus `CODEX_NOTE`: an unbatched
merge or close, a GraphQL mutation, and a command it cannot prove is not a close.
A BATCH-authorized `allow` is unchanged. A session is Codex when either signal
holds: the hook command passes `--codex` (forge's `.codex/hooks.json`), or the
environment has `LANE_AGENT=codex` (the lane launcher's export, which covers a
repo whose registration has no flag). `_gate` converts the ask before its mint
block, so a refused call leaves no consent ticket to spend; `_emit` converts the
two asks that mint nothing (the overlay refusal paths). Residuals:
- A Codex session HRSE2 starts without the lane launcher has neither signal and
  keeps the ask; HRSE2's own `.codex/hooks.json` is another repo.
- A `claude` process started by hand inside a Codex lane inherits
  `LANE_AGENT=codex` and denies where it would ask: the safe direction.
- Text typed into an already-open Codex shell through `write_stdin` runs no
  PreToolUse hook at all. In a lane the gh shim still refuses a close or merge
  with no ticket; outside a lane nothing here stops it. Not fixed here.
"""

from __future__ import annotations

import json
import os
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
import batch_auth  # noqa: E402

# harmonic-forge#1663: at module level, so the arming call stays main's first
# statement (it was on the path only as a side effect of batch_auth's import).
sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "onboard"))


class _Unarmable:
    """Stands in for `manifest_overlay` when it cannot be imported: arming is a
    no-op, and `main` asks on every covered command (pitch change 2)."""

    class OverlayReadRefused(BaseException):
        pass

    def __init__(self, error: BaseException) -> None:
        self.error = f"{type(error).__name__}: {error}"

    def refuse_reads(self, reason: str) -> None:
        pass


try:
    import manifest_overlay  # noqa: E402
except Exception as _exc:  # noqa: BLE001 -- never a silent crash: main asks instead
    manifest_overlay = _Unarmable(_exc)

ASK_REFUSED = ("Overlay read refused in a grant-writing hook (harmonic-forge#1663): {detail}. "
               "batch_gate may not read an app repo's .claude/forge.toml, so it cannot "
               "decide this command -- failing closed to an explicit ask.")


CODEX_NOTE = (" (Codex does not prompt on a hook's ask, harmonic-forge#2017: the operator "
              "runs this command.)")
#: harmonic-forge#2017 pass 1: BATCH is named only where a grant lets the call
#: through, a `gh pr merge` no live grant covers (`batch_auth._diagnose`'s
#: no-grant and unlinked states, or an expired grant). A close, a protected
#: GraphQL mutation, an unprovable command and an overlay ask are the operator's.
CODEX_NOTE_BATCH = CODEX_NOTE[:-2] + ", or BATCHes it.)"
BATCH_CURES = ("[BATCH] No live authorization has a merge target at all.",
               " is not linked to any authorization.", " WAS authorized but EXPIRED ")


def _codex() -> bool:
    """harmonic-forge#2017: True in a Codex session, by its registration flag or
    the launcher's `LANE_AGENT`."""
    return "--codex" in sys.argv[1:] or os.environ.get("LANE_AGENT") == "codex"


def _emit(decision: str, reason: str) -> None:
    if decision == "ask" and _codex():
        decision, reason = "deny", reason + CODEX_NOTE
    print(json.dumps({
        "hookSpecificOutput": {
            "hookEventName": "PreToolUse",
            "permissionDecision": decision,
            "permissionDecisionReason": reason,
        },
    }))


def main() -> None:
    try:
        manifest_overlay.refuse_reads("batch_gate.main")
        unarmable = manifest_overlay if isinstance(manifest_overlay, _Unarmable) else None
    except Exception as exc:  # noqa: BLE001 -- D93: an arming failure asks, never exits 1
        unarmable = _Unarmable(exc)
    try:
        _gate(unarmable)
    except manifest_overlay.OverlayReadRefused as exc:
        _emit("ask", ASK_REFUSED.format(detail=exc))


def _gate(unarmable: _Unarmable | None) -> None:
    try:
        payload = json.load(sys.stdin)
    except Exception:
        return  # can't even read the payload -- nothing to classify, stay silent

    # harmonic-forge#1577 reforge pass 1 fixes: a ticket lives for one Bash call
    # of the thread that minted it. Void what this session's earlier calls minted
    # before anything else, so a ticket left by a call a sibling hook denied, or
    # an ask the operator declined, is gone before this call (an unhookable `$G`
    # spelling) runs. A subagent's call voids only subagent-minted tickets, and a
    # subagent never mints, in a lane or not (harmonic-forge#1824).
    session = str(payload.get("session_id") or "") if isinstance(payload, dict) else ""
    # harmonic-forge#1824: the minting thread; empty or non-string is the main thread.
    agent_id = payload.get("agent_id") if isinstance(payload, dict) else None
    agent = agent_id if isinstance(agent_id, str) else ""
    _void_earlier_tickets(session, agent)

    if payload.get("tool_name") != "Bash":
        return
    command = (payload.get("tool_input") or {}).get("command", "")
    if not command:
        return

    result = batch_auth.decide(command)
    if result is None:
        return  # not gh issue close / gh pr merge -- not this hook's decision
    if agent:
        # Mints nothing (harmonic-forge#1824). Unconditional: the hook's own
        # environment cannot say whether the gh call is a lane's, since a
        # `GH_CONFIG_DIR=<x>-lane1` prefix makes it one (sticky-wicket PATCH).
        # harmonic-forge#1846 AC2: the same deny, naming the #1712 redirect fix
        # only in the predicate's strict `reads_only` form, where batch_auth's
        # segment readers can deny nothing but the reads (re-scope, Q12 b). Imported here only, so a main-thread call pays
        # nothing and the refuse_reads arming stays main's first act (#1663).
        # `except BaseException`: a refused overlay read is one, and must fall
        # back to DENY_SUBAGENT, never reach main's handler, which asks.
        text = DENY_SUBAGENT
        try:
            from block_missing_preclose_inspection import (  # noqa: PLC0415
                REDIRECT_DENY, _redirect_only_unprovable)
            if _redirect_only_unprovable(command, reads_only=True):
                text = REDIRECT_DENY
        except BaseException:  # noqa: BLE001 - any fault keeps the subagent text
            text = DENY_SUBAGENT
        _emit("deny", text)
        return
    if unarmable is not None:
        _emit("ask", ASK_REFUSED.format(
            detail=f"the overlay refusal could not be imported or armed ({unarmable.error})"))
        return
    decision, reason = result
    if decision == "ask" and _codex():
        # harmonic-forge#2017: refused before the mint block, so no ticket exists.
        _emit("deny", reason + (CODEX_NOTE_BATCH if any(cure in reason for cure in BATCH_CURES)
                                else CODEX_NOTE))
        return
    if decision in ("allow", "ask"):
        unmintable = _unmintable(command)
        if unmintable:
            _emit("deny", unmintable)
            return
        if not _mint_tickets(command, session, agent) and _in_lane():
            # Post-verdict check: a ticket that could not be written leaves the
            # shim nothing to spend, so the operator is never asked about it.
            _emit("deny", DENY_UNMINTABLE)
            return
    _emit(decision, reason)


def _in_lane() -> bool:
    try:
        import consent_ticket  # noqa: PLC0415
        return consent_ticket.required(dict(os.environ))
    except Exception:  # noqa: BLE001 - cannot tell: treat as a lane, which denies
        return True


#: harmonic-forge#1577 reforge pass 2, survivor 2: never ask the operator to approve
#: a lane close or merge the shim will refuse for want of a ticket.
DENY_UNMINTABLE = (
    "In a lane, a close or merge runs only as a consent ticket this hook mints, and it "
    "mints one only for a `gh issue close N -R owner/repo` or `gh pr merge N -R owner/repo` "
    "written with literal values in the plain-words grammar, in its own Bash call (harmonic-forge#1577, "
    "harmonic-forge#1814): unquoted, only letters, digits and `_./:=@%+,-` (plus a "
    "mid-word `#`), and quoted text with no `$`, backtick, `\\` or `!` inside double quotes. "
    "Anything else refuses, such as `~`, unquoted `!`, a glob, a brace, a redirection or "
    "a nested `bash -c`; so does a target the hook's two readings of the command disagree "
    "on. The full grammar is the docstring of `plain_words` in "
    "tools/hooks/consent_ticket.py. Retype it that way.")

#: harmonic-forge#1824 (sticky-wicket PATCH, operator decision 24; issuecomment-7610392145):
#: a payload with a non-empty `agent_id` comes from a subagent, which never closes or
#: merges, in a lane or not.
DENY_SUBAGENT = (
    "A subagent never closes or merges: the main thread does "
    "(harmonic-forge#1824). This hook mints no consent ticket for it. "
    "Return the close or merge to the main thread to run.")


def _unmintable(command: str) -> str | None:
    """The deny reason when this process is in a lane and some close or merge in
    `command` would mint no ticket; None otherwise. A failure to tell denies,
    which the operator answers by retyping, never by approving a refused call."""
    try:
        import consent_ticket  # noqa: PLC0415
        if not consent_ticket.required(dict(os.environ)):
            return None
        wanted = max(1, consent_ticket.closes_and_merges(command))
        return DENY_UNMINTABLE if len(consent_ticket.targets(command)) < wanted else None
    except Exception:  # noqa: BLE001 - a lane close or merge with no ticket fails closed
        return DENY_UNMINTABLE


def _void_earlier_tickets(session: str, agent: str = "") -> None:
    """Best effort: a failure leaves earlier tickets to their TTL (residual b's
    window), never changes this call's decision."""
    try:
        import consent_ticket  # noqa: PLC0415
        consent_ticket.void_session(session, agent)
    except Exception:  # noqa: BLE001 - never crash the hook on the ticket store
        pass


def _mint_tickets(command: str, session: str, agent: str = "") -> bool:
    """harmonic-forge#1577 AC5: one single-use consent ticket per close or merge
    target this command names (a literal number and `-R owner/repo`), bound to
    that segment's exact gh argv, so the gh shim can run exactly the close or
    merge this hook allowed or asked about. Never on deny. Returns False when
    a ticket could not be written, which in a lane turns the decision into a
    deny (post-verdict check). The key is the command's words; `session` and
    `agent` only scope the next call's voiding (harmonic-forge#1824)."""
    try:
        import consent_ticket  # noqa: PLC0415
        for repo, number, kind, argv in consent_ticket.targets(command):
            consent_ticket.mint(repo, number, kind, argv, session=session, agent=agent)
    except Exception:  # noqa: BLE001 - a ticket is optional here; its absence fails closed later
        return False
    return True


if __name__ == "__main__":
    main()
