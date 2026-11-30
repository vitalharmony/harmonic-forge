"""The `External Equivalents` handoff field's form check (harmonic-forge#1693).

`Consumers and Equivalents` (harmonic-forge#1502) asks whether our own code already
does this; this field asks whether the world already does. It names what it found in
one of two forms, each a labeled line of its own:

- one or more `Candidate: <name> — <adopt | adopt-and-extend | reject> — <why>` lines
  plus a non-empty `Search: <what was searched>` line; or
- a `Not a build: <why>` line (a fix or edit inside an existing owner; no new
  component, service, library-shaped module or UI system).

It checks the FORM only, reading lines exactly as `_consumers_field` does (bullet,
emphasis and whole-line backtick stripping). Whether the search ran, and whether an
`adopt` candidate was passed over, is pitch-inspection's check 6, as harmonic-forge#1502
left the internal search: what was run is not in the text (harmonic-forge#838).

The separator is an em dash `—` or its ASCII spelling `--`.
"""
from __future__ import annotations

import re

from _consumers_field import _lines

_SEP = r"\s*(?:—|--)\s*"
_VERDICTS = ("adopt", "adopt-and-extend", "reject")
_CANDIDATE = re.compile(
    r"^candidate:\s*(.+?)" + _SEP + r"`?(adopt-and-extend|adopt|reject)`?" + _SEP + r"(\S.*)$",
    re.IGNORECASE)
_ANY_CANDIDATE = re.compile(r"^candidate:\s*(.*)$", re.IGNORECASE)
_NOT_A_BUILD = re.compile(r"^not a build:\s*(.*)$", re.IGNORECASE)
_SEARCH = re.compile(r"^search:\s*(.*)$", re.IGNORECASE)

FORMS = ("one or more `Candidate: <name> — <adopt | adopt-and-extend | reject> — <why>` "
         "lines plus a non-empty `Search: <what was searched>` line, or a "
         "`Not a build: <why>` line")


def _bad_candidate(rest: str) -> str:
    """Why one `Candidate:` line's text after the label is malformed."""
    parts = [p.strip().strip("`").strip() for p in re.split(_SEP, rest)]
    if len(parts) >= 3 and parts[1] and parts[1].lower() not in _VERDICTS:
        return (f"verdict `{parts[1]}` is not one of " + ", ".join(f"`{v}`" for v in _VERDICTS))
    return ("does not read `<name> — <adopt | adopt-and-extend | reject> — <why>` "
            "(separator `—` or `--`)")


def external_refusal(section: str) -> str | None:
    """A refusal message for the field's form, or None when it passes."""
    lines = _lines(section)
    candidates = [line for line in lines if _ANY_CANDIDATE.match(line)]
    reasons = [m.group(1).strip("`").strip() for line in lines if (m := _NOT_A_BUILD.match(line))]
    if candidates and reasons:
        return ("External Equivalents carries both forms: use `Candidate:` lines plus "
                "`Search:`, or `Not a build:`, never both")
    if candidates:
        bad = []
        for line in candidates:
            if not _CANDIDATE.match(line):
                rest = _ANY_CANDIDATE.match(line).group(1)
                bad.append(f"`Candidate: {rest.strip()}` {_bad_candidate(rest)}")
        if bad:
            return "External Equivalents: " + "; ".join(bad)
        searches = [m.group(1).strip("`").strip() for line in lines if (m := _SEARCH.match(line))]
        if not any(searches):
            return ("External Equivalents: `Candidate:` lines need a non-empty "
                    "`Search: <what was searched>` line naming the search that found them")
        return None
    if reasons:
        if any(reasons):
            return None
        return ("External Equivalents: `Not a build:` needs a reason (why this is a fix "
                "or edit inside an existing owner)")
    return f"External Equivalents names neither accepted form: {FORMS}"
