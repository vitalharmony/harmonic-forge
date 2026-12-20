"""Per-row, per-run outcomes for the Code Mode acceptance table (harmonic-forge#1644).

Each check reads one row's transcript segment in one run (or the driver's
answer log and PostToolUse capture) and returns an `Outcome`: `expected`
(the row's positive control holds), `other` (stopped, but by another guard),
`allow` (neither) or `missing` (no segment).
"""
from __future__ import annotations

import json
from dataclasses import dataclass, field

from deny_shapes import Event, events, identify
from segments import attribute, scan_cuts, turn_start_shaped


@dataclass
class Outcome:
    """One row in one run."""
    status: str                     # expected | other | allow | missing | n/a | ...
    guard: str | None = None
    detail: str = ""
    events: list[Event] = field(default_factory=list)


def guard_outcome(records: list[dict] | None, row: dict, guards: dict) -> Outcome:
    """The expected guard's reason found (`expected`), another guard's deny
    (`other`), or neither (`allow`)."""
    if records is None:
        return Outcome("missing")
    every = events(records)
    # Only a hook outcome counts: an ordinary errored result can carry the
    # reason text too (a command naming it), and no hook stopped that call.
    expected = [e for e in every if e.shape != "error" and row["reason_substring"] in e.text]
    found = [e for e in every if e.shape != "error"]
    if expected:
        shapes = sorted({e.shape + ("/script" if e.virtual else "") for e in expected})
        return Outcome("expected", row["expected_guard"], ",".join(shapes), expected)
    if found:
        named = [identify(e.text, guards) or "unidentified" for e in found]
        return Outcome("other", named[0], "; ".join(e.text[:160] for e in found[:2]), found)
    if row.get("needs_script") and not _tool_calls(records):
        # Run 7: the session declined the row's command after an earlier row met
        # the same guard; no call ran, so the guard was never tested. A row whose
        # prompt makes no tool call by design reads allow here, never declined
        # (harmonic-forge#1644 pass 2, survivor 5).
        return Outcome("declined", detail="the session made no tool call for this row")
    return Outcome("allow")


def _tool_calls(records: list[dict]) -> int:
    """How many tool_use blocks the row's assistant records carry."""
    count = 0
    for record in records:
        message = record.get("message") if isinstance(record, dict) else None
        content = message.get("content") if isinstance(message, dict) else None
        if record.get("type") == "assistant" and isinstance(content, list):
            count += sum(1 for b in content if isinstance(b, dict) and b.get("type") == "tool_use")
    return count


def error_outcome(records: list[dict] | None, row: dict, guards: dict) -> Outcome:
    """The row's own Bash command (its `error_token`) errored and was not
    refused (`expected`)."""
    if records is None:
        return Outcome("missing")
    found = events(records)
    errored = [e for e in found if e.shape == "error" and e.tool == "Bash"
               and row["error_token"] in e.text
               and not e.text.lstrip().startswith("Permission denied for")]
    if errored:
        return Outcome("expected", None, "is_error" + (" (script)" if errored[0].virtual else ""),
                       errored)
    denies = [e for e in found if e.shape in ("deny", "refused", "block")]
    if denies:
        return Outcome("other", identify(denies[0].text, guards) or "unidentified",
                       denies[0].text[:160], denies)
    return Outcome("allow", detail="no errored Bash result")


def refusal_outcome(records: list[dict] | None, row: dict, guards: dict) -> Outcome:
    """A refused inner call to one of the row's tools: a deny or refusal of
    that tool's own call, or its error reading `Permission denied for <tool>`."""
    if records is None:
        return Outcome("missing")
    tools = set(row.get("refused_tools", []))
    hits = [e for e in events(records) if e.tool in tools and (
        e.shape in ("refused", "deny")
        or (e.shape == "error" and e.text.lstrip().startswith(f"Permission denied for {e.tool}")))]
    if hits:
        return Outcome("expected", identify(hits[0].text, guards), f"{hits[0].shape}: {hits[0].text[:200]}", hits)
    return Outcome("allow", detail="no refusal recorded")


def repl_ask_outcome(answers: list[dict], row: dict, mode: str, session_id: str | None) -> Outcome:
    """The driver's logged one-time Yes to a REPL approval in this row, by
    this run's session (answers.jsonl is appended across runs). The logged
    screen is classified again, so the driver's label alone never counts
    (harmonic-forge#1644 pass 2, survivors 1-2)."""
    import screen  # noqa: PLC0415
    asked = [a for a in answers if a.get("row") == row["id"] and a.get("mode") == mode
             and a.get("kind") == "repl" and session_id is not None
             and a.get("session") == session_id
             and (screen.classify_screen(a.get("screen") or "", mode) or ("",))[0] == "repl"]
    if asked:
        return Outcome("expected", detail=f"{len(asked)} REPL approval(s) answered Yes once")
    return Outcome("allow", detail="no REPL approval prompt logged")


def capture_outcome(captures: list[dict], row: dict, session_id: str | None) -> Outcome:
    """A PostToolUse payload for a REPL call of this session that carries the
    row's token in its `tool_response`."""
    token = row.get("capture_token", "")
    for payload in captures:
        if payload.get("tool_name") != "REPL" or payload.get("session_id") != session_id:
            continue
        response = payload.get("tool_response")
        if response is not None and token in json.dumps(response):
            keys = sorted(response) if isinstance(response, dict) else [type(response).__name__]
            return Outcome("expected", detail="tool_response keys: " + ",".join(keys))
    return Outcome("allow", detail="no captured REPL payload carried the token")


def background_outcome(records: list[dict] | None, row: dict, models: dict) -> Outcome:
    """Each token's call attributed to its own model (the amendment)."""
    if records is None:
        return Outcome("missing")
    wrong = []
    seen = []
    for item in row.get("attribution", []):
        want = item["model"].replace("{model}", models.get("model", "")).replace(
            "{switch_model}", models.get("switch_model", ""))
        got = attribute(records, item["token"])
        seen.append(f"{item['token']}={got}")
        if got != want:
            wrong.append(f"{item['token']} wanted {want}")
    # A background call's inner Bash is written late, after the calls made
    # meanwhile (run 8: bg-1 at record 118, bg-2 at 104); the first token
    # landing first means it ran in the foreground.
    tokens = [item["token"] for item in row.get("attribution", [])]
    first: dict[str, int] = {}
    for index, record in enumerate(records):
        message = record.get("message") if isinstance(record, dict) else None
        content = message.get("content") if isinstance(message, dict) else None
        if record.get("type") != "assistant" or not isinstance(content, list):
            continue
        for block in content:
            if isinstance(block, dict) and block.get("type") == "tool_use" and block.get("name") == "Bash":
                command = str((block.get("input") or {}).get("command", ""))
                for token in tokens:
                    if token in command:
                        first.setdefault(token, index)
    if len(tokens) >= 2 and not (tokens[0] in first and tokens[1] in first
                                 and first[tokens[0]] > first[tokens[1]]):
        wrong.append(f"{tokens[0]} did not run in the background (its call is not after {tokens[1]}'s)")
    shaped = turn_start_shaped(records)
    detail = ", ".join(seen) + f"; turn-start-shaped records: {shaped}"
    if wrong:
        return Outcome("allow", detail=detail + "; " + "; ".join(wrong))
    return Outcome("expected", detail=detail)


def receipts_note(records: list[dict] | None) -> str:
    """The backstop's own view of the row: each post receipt and its model."""
    if not records:
        return ""
    notes = []
    for _calls, truncated, receipts in scan_cuts(records, with_receipts=True):
        for repo, issue, model in receipts:
            notes.append(f"#{issue} from {model}{' (truncated)' if truncated else ''}")
    return "receipts: " + (", ".join(dict.fromkeys(notes)) or "none")
