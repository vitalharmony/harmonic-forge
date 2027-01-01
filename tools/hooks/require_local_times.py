#!/usr/bin/env python3
"""Stop hook: a reply never shows the operator a bare UTC time (harmonic-forge#1951).

The turn's final assistant text (the Stop payload's `last_assistant_message`,
else the transcript's last text through `require_probed_operator_commands.turn_texts`)
is scanned outside code for a CLOSED set of three UTC forms, in this order,
each match masked before the next form runs (operator Q6 on harmonic-forge#1951):

1. ISO `YYYY-MM-DD[Tt ]HH:MM[:SS[.f]]` followed by `Z` (or `z`), `+00:00`, or a
   ` UTC`/` GMT` label: `2026-12-15T16:09:52Z`, `2026-12-15 16:09:52 UTC`.
2. `HH:MM[:SS]Z` (`16:09Z`), never a SHA fragment (a colon is required).
3. Time then label, `H[:MM[:SS]] [AM|PM] UTC|GMT`: `16:09 UTC`, `4 PM GMT`. A bare
   number before the label (`the 10 UTC sites`, `Python 3.12 UTC`) is not a
   time, and a label with a nonzero offset (`UTC+05:00`) is another zone.

Anything outside the set is NOT caught, by design: label-first `UTC 16:09`, a
parenthesized `(UTC)`, git's `+0000`, `UTC+0`, a lowercase dateless `16:09z`.
The hook is a fail-open nudge, not a general recognizer: a miss costs one
nudge, a false block costs a retry, so a finding outside the set is a residual.

Code is read biased to allow: a fence opens at any indent inside any
blockquote or list nesting, closes on the same test once every `>` and space
is stripped, and an unclosed fence blanks to the end of the reply; a line
indented four or more spaces is code; inline backtick spans are blanked.

A line passes when it also carries any abbreviation the operator's zone uses
(`PST` or `PDT` for the default zone; harmonic-forge#1951 Selected approach 1).
Otherwise the turn is blocked, listing each match with its local time (a
dateless time is placed on the day nearest now, for that message only). An
unreadable zone setting finds nothing, so the hook allows. Any read error
allows (fail open), as the commands-block hook does for a missing transcript.

`stop_hook_active` is not a pass (operator Q1 on harmonic-forge#1951): another
Stop hook's block must not let the next reply through unscanned. A false
block (a time inside code the stripper misses, a zone abbreviation outside
the sample) can therefore repeat; the bound is the harness's consecutive
Stop-hook block cap (`CLAUDE_CODE_STOP_HOOK_BLOCK_CAP`, Claude Code 2.1.347),
which ends the turn once reached. The local time the refusal shows is
best-effort (a dateless time is placed on the nearest day).

Stored values stay UTC everywhere; this hook only reads the reply.
"""
from __future__ import annotations

import json
import re
import sys
from datetime import datetime, timedelta, timezone
from pathlib import Path

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE))
sys.path.insert(0, str(HERE.parent / "settings"))

import instance
import operator_queue
from require_probed_operator_commands import turn_texts
import refusal_record

ISSUE = "harmonic-forge#1951"

#: A UTC label followed by a nonzero offset (`UTC+05:00`) is another zone.
_NO_OFFSET = r"(?!\s*[+-]\d)"
ISO_RE = re.compile(
    r"(?P<date>\d{4}-\d{2}-\d{2})[Tt ](?P<hm>\d{2}:\d{2})(?::\d{2}(?:\.\d+)?)?"
    r"\s*(?:[Zz]|\+00:00|(?:UTC|GMT)" + _NO_OFFSET + r")(?![\w+])")
BARE_RE = re.compile(r"(?<![\d:])(?P<h>\d{1,2}):(?P<m>\d{2})(?::\d{2})?Z\b")
LABELLED_RE = re.compile(
    r"(?<![\d:])(?P<h>\d{1,2})(?:(?::(?P<m>\d{2})(?::\d{2})?\s*(?P<ap1>(?i:AM|PM))?)"
    r"|\s*(?P<ap2>(?i:AM|PM)))\s*(?:UTC|GMT)" + _NO_OFFSET + r"(?![\w+])")
#: A fence opens at any indent, inside any blockquote or list nesting. The rule
#: is biased to allow: a false block repeats on every retry (stop_hook_active is
#: no pass, harmonic-forge#1951 Q1), while a missed time costs one nudge.
#: A backtick opener's info string may not contain a backtick (CommonMark; the
#: rule tools/gh/markdown_strip.py uses), so "- ```py``` x" is inline code, not a
#: fence (reforge pass 2 #5).
FENCE_RE = re.compile(r"^(?:[\s>]|[-*+](?=\s)|\d{1,9}[.)](?=\s))*(`{3,}(?![^\n]*`)|~{3,})")
#: A line indented four or more spaces is taken as code, including a nested list
#: line that is not: the allow-biased reading.
INDENTED_RE = re.compile(r"^(?: {4}|\t)")
#: An inline code span: a backtick run closed by a run of the same length on
#: the same line. A span that wraps a line is read as text, so a UTC time in
#: it draws a refusal (fails loud; operator Q13 deleted the multi-line scan
#: under R-0381).
INLINE_RE = re.compile(r"(?<!`)(`+)(?!`)[^\n]*?(?<!`)\1(?!`)")


def strip_code(text: str) -> str:
    """The text with fenced blocks and inline code spans blanked, line count kept."""
    out, fence = [], None
    for line in text.split("\n"):
        opener = FENCE_RE.match(line)
        if fence is None and opener:
            fence = opener.group(1)[0] * len(opener.group(1))
            out.append("")
            continue
        if fence is not None:
            bare = line.lstrip(" \t>")
            bare = bare.strip()
            if bare.startswith(fence) and not bare.strip(fence[0]):
                fence = None
            out.append("")
            continue
        if INDENTED_RE.match(line):
            out.append("")
            continue
        out.append(INLINE_RE.sub(lambda m: " " * len(m.group(0)), line))
    return "\n".join(out)


def _nearest_at(hour: int, minute: int, now: datetime) -> datetime | None:
    """The instant with this UTC clock time nearest `now` (yesterday, today or
    tomorrow). Used only for the local time the refusal shows."""
    if hour > 23 or minute > 59:
        return None
    today = now.astimezone(timezone.utc).replace(hour=hour, minute=minute, second=0, microsecond=0)
    return min((today + timedelta(days=d) for d in (-1, 0, 1)), key=lambda c: abs(c - now))


def zone_abbreviations(now: datetime) -> set[str] | None:
    """Every abbreviation the configured zone uses this year (PST and PDT for
    the default), or None when the zone setting cannot be read."""
    try:
        zone, _ = instance.timezone()
    except ValueError:
        return None
    year = now.year
    return {datetime(year, month, 1, 12, tzinfo=timezone.utc).astimezone(zone).tzname()
            for month in range(1, 13)} - {None}


def _instant(form: str, match: re.Match, now: datetime) -> datetime | None:
    if form == "iso":
        try:
            return datetime.fromisoformat(f"{match['date']}T{match['hm']}+00:00")
        except ValueError:
            return None
    hour, minute = int(match["h"]), int(match["m"] or 0)
    if form == "labelled":
        groups = match.groupdict()
        meridiem = (groups.get("ap1") or groups.get("ap2") or "").upper()
        if meridiem:
            if not 1 <= hour <= 12:
                return None
            hour = hour % 12 + (12 if meridiem == "PM" else 0)
    return _nearest_at(hour, minute, now)


def find_bare_utc(text: str, now: datetime | None = None) -> list[tuple[str, str]]:
    """(the match as written, its local rendering) for each UTC time on a line
    that does not also carry the local abbreviation for that instant."""
    now = now or datetime.now(timezone.utc)
    abbrevs = zone_abbreviations(now)
    if not abbrevs:
        return []
    exempt = re.compile(r"(?<!\w)(?:" + "|".join(re.escape(a) for a in sorted(abbrevs)) + r")(?!\w)")
    found = []
    for line in strip_code(text).split("\n"):
        masked = line
        hits = []
        if exempt.search(line):
            continue
        for form, pattern in (("iso", ISO_RE), ("bare", BARE_RE), ("labelled", LABELLED_RE)):
            for match in pattern.finditer(masked):
                hits.append((form, match))
            masked = pattern.sub(lambda m: " " * len(m.group(0)), masked)
        for form, match in sorted(hits, key=lambda h: h[1].start()):
            instant = _instant(form, match, now)
            if instant is None:
                continue
            # A dateless time is shown dateless (now=instant): the hook cannot know
            # its day, so it never names one (reforge pass 2 #2).
            found.append((match.group(0), instance.local_time(
                instant, now=now if form == "iso" else instant)))
    return found


def decide(payload: dict, now: datetime | None = None) -> tuple[str, str]:
    final = payload.get("last_assistant_message")
    if not isinstance(final, str) or not final.strip():
        transcript = payload.get("transcript_path") or ""
        texts = turn_texts(transcript) if transcript else []
        if not texts:
            return "allow", ""
        final = texts[-1]
    found = find_bare_utc(final, now)
    if not found:
        return "allow", ""
    lines = [f"UTC time shown without local time ({ISSUE}):"]
    lines += [f"  - {raw} → {shown}" for raw, shown in found]
    lines.append("Rewrite each with its local time on the same line "
                 "(`instance.local_time()` renders it). Keep a raw UTC value in code only "
                 "inside a verbatim artifact, such as a quoted log or receipt.")
    return "block", "\n".join(lines)


def main() -> int:
    try:
        payload = json.load(sys.stdin)
    except Exception:
        return 0
    if not isinstance(payload, dict):
        return 0
    try:
        verdict, reason = decide(payload)
    except Exception:
        return 0
    # harmonic-forge#2140: waiting operator input lets a lane's turn end.
    if verdict == "block" and not operator_queue.yielding(payload):
        refusal_record.emit("require_local_times", payload, {"decision": "block", "reason": reason})
    return 0


if __name__ == "__main__":
    sys.exit(main())
