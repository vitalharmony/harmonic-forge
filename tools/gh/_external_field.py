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

The separator is an em dash `—` or its ASCII spelling `--`. A `Candidate:` line splits
at its first two separators: the name holds no separator (a single hyphen is not one),
the FIRST field after the name is the verdict and must be exactly one of the three, and
the reason is the rest, separators and all. So `pkg — maybe — reject — x` reads verdict
`maybe` and refuses (harmonic-forge#1693 preclose pass 1).

A name, reason or Search value is unfilled, and refuses, when it is empty, has no
letter or digit, or begins with `{` (the template's own placeholder, closed or wrapped
onto the next line). A brace later in the value is prose and passes, so
`Search: PyPI for {config} loaders` is filled.

Residual, shared with `Consumers and Equivalents` (harmonic-forge#838 and #920
sticky-wicket rulings, recorded in `_lines`'s docstring: no fence or comment parsing):
a label inside an `<!-- … -->` comment counts as a line like any other, and the
section itself is split by `l1_post`'s shared `heading_content`. This field adds no
Markdown lexing of its own.
"""
from __future__ import annotations

import re

from _consumers_field import _lines

_SEP = r"\s*(?:—|--)\s*"
_VERDICTS = ("adopt", "adopt-and-extend", "reject")
_ANY_CANDIDATE = re.compile(r"^candidate:\s*(.*)$", re.IGNORECASE)
_NOT_A_BUILD = re.compile(r"^not a build:\s*(.*)$", re.IGNORECASE)
_SEARCH = re.compile(r"^search:\s*(.*)$", re.IGNORECASE)
_ALNUM = re.compile(r"[^\W_]")

FORMS = ("one or more `Candidate: <name> — <adopt | adopt-and-extend | reject> — <why>` "
         "lines plus a non-empty `Search: <what was searched>` line, or a "
         "`Not a build: <why>` line")


def _value(text: str) -> str:
    return text.strip().strip("`").strip()


def _unfilled(value: str) -> bool:
    """Empty, punctuation or formatting only, or opening with a `{…}` template span."""
    return not _ALNUM.search(value) or value.lstrip().startswith("{")


def _bad_candidate(rest: str) -> str | None:
    """Why one `Candidate:` line's text after the label is malformed, or None."""
    parts = [_value(p) for p in re.split(_SEP, rest, maxsplit=2)]
    if len(parts) < 3 or not parts[2]:
        return ("does not read `<name> — <adopt | adopt-and-extend | reject> — <why>` "
                "(separator `—` or `--`)")
    name, verdict, reason = parts
    if verdict.lower() not in _VERDICTS:
        return (f"verdict `{verdict}` is not one of " + ", ".join(f"`{v}`" for v in _VERDICTS))
    if _unfilled(name):
        return "names no candidate (the name is empty, punctuation only or a `{…}` placeholder)"
    if _unfilled(reason):
        return "gives no reason (the reason is punctuation only or a `{…}` placeholder)"
    return None


def is_not_a_build(section: str) -> bool:
    """True when the field claims `Not a build:` and carries no `Candidate:` line
    (harmonic-forge#1718: R-0238 trigger 6 reads this; the form check below does not)."""
    lines = _lines(section)
    return (any(_NOT_A_BUILD.match(line) for line in lines)
            and not any(_ANY_CANDIDATE.match(line) for line in lines))


def external_refusal(section: str) -> str | None:
    """A refusal message for the field's form, or None when it passes."""
    lines = _lines(section)
    candidates = [m.group(1) for line in lines if (m := _ANY_CANDIDATE.match(line))]
    reasons = [_value(m.group(1)) for line in lines if (m := _NOT_A_BUILD.match(line))]
    if candidates and reasons:
        return ("External Equivalents carries both forms: use `Candidate:` lines plus "
                "`Search:`, or `Not a build:`, never both")
    if candidates:
        bad = [f"`Candidate: {rest.strip()}` {why}"
               for rest in candidates if (why := _bad_candidate(rest))]
        if bad:
            return "External Equivalents: " + "; ".join(bad)
        searches = [_value(m.group(1)) for line in lines if (m := _SEARCH.match(line))]
        if all(_unfilled(search) for search in searches):
            return ("External Equivalents: `Candidate:` lines need a filled "
                    "`Search: <what was searched>` line naming the search that found them "
                    "(not empty, punctuation only or a `{…}` placeholder)")
        return None
    if reasons:
        if not all(_unfilled(reason) for reason in reasons):
            return None
        return ("External Equivalents: `Not a build:` needs a reason (why this is a fix "
                "or edit inside an existing owner), not empty, punctuation only or a "
                "`{…}` placeholder")
    return f"External Equivalents names neither accepted form: {FORMS}"
