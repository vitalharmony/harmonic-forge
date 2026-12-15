#!/usr/bin/env python3
"""UserPromptSubmit hook: a typed grant line gets its keyword's mechanism text
(harmonic-forge#1775).

`rules/lane-shorthand.md` loads in every session, so it keeps only each grant
keyword's grammar (heading, Grammar, Direction, Meaning, the FORCE and UI line
tables, R-0117 and R-0118). The rest of each section lives in
`rules/lane-tooling-reference.md` under the same heading, which no session
loads. When the prompt carries a line that keyword's authorizer would grant,
this hook returns that keyword's section as its own `additionalContext`.

Why a separate hook and not `expand_lane_shorthand.py`'s output (operator
ruling on the pitch-inspection, decision 2): Claude Code caps each hook's
`additionalContext` string at 10,000 characters and replaces a longer one with
a short preview. That hook's string already carries the R-0212 live issue
re-read, which alone can pass the cap, so text appended there would not reach
the model. Here the string is this hook's alone and is kept under `BUDGET`.

Recognition is authorization (harmonic-forge#1775 round 1, PATCH verdict): a
keyword's section is returned exactly when its own authorizer in
`expand_lane_shorthand.py` would grant the line. BATCH when `batch_keys()` is
non-empty (any directive line, any indentation, provenance-gated); IMC, FORCE,
PARK, SCAN and UI when the authorizer's `dry_run=True` (harmonic-forge#1639;
IMC's added by harmonic-forge#1775 round 2) returns `ok`. A dry run runs every
check and stops before any lock, read or write of grant state, so it answers
the same whether the parallel real hook has written yet. A line the authorizer
refuses (wrong scope, no keys, LANE unset, IMC off the first line or indented,
quoted, pasted) returns nothing. Accepted residual, over-delivery only: a
would-grant whose real write then fails, and IMC's label refusal (the dry run
stops before the label read), still get text.

Headings are read outside fenced code blocks only (the fence rule BATCH uses,
`directive_lines`), so an example heading inside a fence, or after an
unterminated one, is never taken for a section.

Never raises and writes nothing: an unreadable reference file, a missing
section or a section with no body becomes one line saying so; any other failure prints nothing. The
grant itself is written by `expand_lane_shorthand.py`, which this hook does
not touch, so a failure here never costs the operator a grant.

Known gap (operator ruling, decision 4): the text arrives once, on the prompt
that typed the line, so a `/clear` or `/compact` while the grant is live drops
it; harmonic-forge#1776's session-start digest covers that.
"""
from __future__ import annotations

import json
import os
import re
import sys
from pathlib import Path

HERE = Path(__file__).resolve().parent
REFERENCE_PATH = HERE.parents[1] / "rules" / "lane-tooling-reference.md"
REFERENCE_NAME = "rules/lane-tooling-reference.md"

#: Under Claude Code's 10,000-character cap on one hook's additionalContext.
BUDGET = 9500

HEADER = "Grant mechanism for the line you typed (harmonic-forge#1775), from " + REFERENCE_NAME + ":"


def _authorizers():
    """`expand_lane_shorthand`: the authorizers whose answer this hook follows."""
    if str(HERE) not in sys.path:
        sys.path.insert(0, str(HERE))
    import expand_lane_shorthand  # noqa: PLC0415

    return expand_lane_shorthand


def keywords(prompt: str, session_id: str | None, lane: str | None) -> list[str]:
    """The grant keywords whose authorizer would grant this prompt, in output order."""
    els = _authorizers()
    found: list[str] = []
    if els.batch_keys(prompt):
        found.append("BATCH")
    dry_runs = (
        ("IMC", lambda: els.authorize_imc(prompt, session_id, lane, dry_run=True)),
        ("FORCE", lambda: els.authorize_force(prompt, session_id, lane, dry_run=True)),
        ("PARK", lambda: els.authorize_park(prompt, session_id, lane, dry_run=True)),
        ("RESUME", lambda: els.authorize_resume(prompt, lane, dry_run=True)),
        ("SCAN", lambda: els.authorize_scan(prompt, session_id, dry_run=True)),
        ("UI", lambda: els.authorize_ui(prompt, session_id, lane, dry_run=True)),
    )
    for key, dry in dry_runs:
        result = dry()
        if result is not None and result.ok is True:
            found.append(key)
    return found


def _sections(text: str) -> dict[str, str]:
    """`{KEY: section text, heading included}` for every `## `KEY`` heading
    outside a fenced code block."""
    lines = text.splitlines()
    outside = {index for index, _ in _authorizers().directive_lines(text)}
    heads = [i for i in sorted(outside) if lines[i].startswith("## ")]
    out: dict[str, str] = {}
    for n, start in enumerate(heads):
        head = re.match(r"## `([A-Z]+)`", lines[start])
        if head is None:
            continue
        end = heads[n + 1] if n + 1 < len(heads) else len(lines)
        out.setdefault(head.group(1), "\n".join(lines[start:end]).strip())
    return out


def _unavailable(key: str, reason: str) -> str:
    return f"{key} mechanism text unavailable ({REFERENCE_NAME}: {reason})"


def build_context(prompt: str, session_id: str | None = None, lane: str | None = None,
                  reference_path: Path | None = None, budget: int = BUDGET) -> str:
    """The additionalContext for `prompt`, or "" when no authorizer would grant it."""
    keys = keywords(prompt, session_id, lane)
    if not keys:
        return ""
    path = reference_path if reference_path is not None else REFERENCE_PATH
    try:
        found = _sections(path.read_text(encoding="utf-8"))
        read_error = None
    except (OSError, UnicodeDecodeError) as exc:
        found, read_error = {}, getattr(exc, "strerror", None) or type(exc).__name__
    parts = [HEADER]
    for key in keys:
        if read_error is not None:
            parts.append(_unavailable(key, read_error))
            continue
        section = found.get(key)
        if section is None:
            parts.append(_unavailable(key, f"no ## `{key}` section"))
            continue
        heading, _, body = section.partition("\n")
        if not body.strip():
            parts.append(_unavailable(key, f"the ## `{key}` section is empty"))
            continue
        if len("\n\n".join([*parts, section])) >= budget:
            parts.append(f"{key} mechanism text cut for size (this hook's {budget}-character "
                         f"budget): read {REFERENCE_NAME} § {heading.removeprefix('## ')}")
            continue
        parts.append(section)
    context = "\n\n".join(parts)
    return context if len(context) < budget else context[:budget - 1]


def main() -> None:
    try:
        payload = json.load(sys.stdin)
        prompt = payload.get("prompt", "") if isinstance(payload, dict) else ""
        if not isinstance(prompt, str) or not prompt:
            return
        session_id = payload.get("session_id")
        context = build_context(prompt, session_id if isinstance(session_id, str) else None,
                                os.environ.get("LANE"))
    except Exception:  # noqa: BLE001 -- never cost the operator a prompt
        return
    if context:
        print(json.dumps({"hookSpecificOutput": {"hookEventName": "UserPromptSubmit",
                                                 "additionalContext": context}}))


if __name__ == "__main__":
    main()
