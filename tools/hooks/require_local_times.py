#!/usr/bin/env python3
"""Stop hook: a reply never shows the operator a bare UTC time (harmonic-forge#1951).

The turn's final assistant text (`require_probed_operator_commands.turn_texts`)
is scanned outside fenced code and inline backtick spans for three forms, in
this order, each match masked before the next form runs:

1. ISO-8601 with a UTC offset or label: `2026-12-15T16:09:52Z`,
   `2026-12-15 16:09:52 UTC`, `...+00:00`.
2. A bare `HH:MMZ` (`16:09Z`), never a SHA fragment (a colon is required).
3. A labelled clock time: `16:09 UTC`, `4 PM GMT`. A bare number before the
   label (`the 10 UTC sites`, `Python 3.12 UTC`) is not a time.

A line passes when it also carries the operator's local zone abbreviation for
that instant (`PST`/`PDT` for the default zone), as `instance.local_time()`
writes it. Otherwise the turn is blocked once, listing each match with its
local time. `stop_hook_active` allows, so a reply that must quote a raw
timestamp cannot loop, and any read error allows (fail open), as the
commands-block hook does for a missing transcript.

Stored values stay UTC everywhere; this hook only reads the reply.
"""
from __future__ import annotations

import json
import re
import sys
from datetime import datetime, timezone
from pathlib import Path

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE))
sys.path.insert(0, str(HERE.parent / "settings"))

import instance  # noqa: E402
from require_probed_operator_commands import turn_texts  # noqa: E402

ISSUE = "harmonic-forge#1951"

ISO_RE = re.compile(
    r"(?P<date>\d{4}-\d{2}-\d{2})[T ](?P<hm>\d{2}:\d{2})(?::\d{2}(?:\.\d+)?)?"
    r"\s*(?:Z|\+00:00|UTC|GMT)\b")
BARE_RE = re.compile(r"(?<![\d:])(?P<h>\d{1,2}):(?P<m>\d{2})(?::\d{2})?Z\b")
LABELLED_RE = re.compile(
    r"(?<![\d:])(?P<h>\d{1,2})(?:(?::(?P<m>\d{2})(?::\d{2})?\s*(?P<ap1>(?i:AM|PM))?)"
    r"|\s*(?P<ap2>(?i:AM|PM)))\s*(?:UTC|GMT)\b")
FENCE_RE = re.compile(r"^\s*(`{3,}|~{3,})")
INLINE_RE = re.compile(r"(`+)[^\n]*?\1")
ABBREV_RE = re.compile(r"\s(\S+) \(\d{2}:\d{2}Z\)$")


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
            if line.strip().startswith(fence) and not line.strip().strip(fence[0]):
                fence = None
            out.append("")
            continue
        out.append(INLINE_RE.sub(lambda m: " " * len(m.group(0)), line))
    return "\n".join(out)


def _today_at(hour: int, minute: int, now: datetime) -> datetime | None:
    if hour > 23 or minute > 59:
        return None
    return now.astimezone(timezone.utc).replace(hour=hour, minute=minute, second=0, microsecond=0)


def _instant(form: str, match: re.Match, now: datetime) -> datetime | None:
    if form == "iso":
        try:
            return datetime.fromisoformat(f"{match['date']}T{match['hm']}+00:00")
        except ValueError:
            return None
    hour, minute = int(match["h"]), int(match["m"] or 0)
    if form == "labelled":
        meridiem = (match["ap1"] or match["ap2"] or "").upper()
        if meridiem:
            if not 1 <= hour <= 12:
                return None
            hour = hour % 12 + (12 if meridiem == "PM" else 0)
    return _today_at(hour, minute, now)


def find_bare_utc(text: str, now: datetime | None = None) -> list[tuple[str, str]]:
    """(the match as written, its local rendering) for each UTC time on a line
    that does not also carry the local abbreviation for that instant."""
    now = now or datetime.now(timezone.utc)
    found = []
    for line in strip_code(text).split("\n"):
        masked = line
        hits = []
        for form, pattern in (("iso", ISO_RE), ("bare", BARE_RE), ("labelled", LABELLED_RE)):
            for match in pattern.finditer(masked):
                hits.append((form, match))
            masked = pattern.sub(lambda m: " " * len(m.group(0)), masked)
        for form, match in sorted(hits, key=lambda h: h[1].start()):
            instant = _instant(form, match, now)
            if instant is None:
                continue
            shown = instance.local_time(instant, now=now)
            abbrev = ABBREV_RE.search(shown)
            if abbrev and re.search(rf"(?<!\w){re.escape(abbrev.group(1))}(?!\w)", line):
                continue
            found.append((match.group(0), shown))
    return found


def decide(payload: dict, now: datetime | None = None) -> tuple[str, str]:
    if payload.get("stop_hook_active"):
        return "allow", ""
    transcript = payload.get("transcript_path") or ""
    if not transcript:
        return "allow", ""
    texts = turn_texts(transcript)
    if not texts:
        return "allow", ""
    found = find_bare_utc(texts[-1], now)
    if not found:
        return "allow", ""
    lines = [f"UTC time shown without local time ({ISSUE}):"]
    lines += [f"  - {raw} → {shown}" for raw, shown in found]
    lines.append("Rewrite each with its local time on the same line "
                 "(`instance.local_time()` renders it), or put a raw value in backticks.")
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
    if verdict == "block":
        print(json.dumps({"decision": "block", "reason": reason}))
    return 0


if __name__ == "__main__":
    sys.exit(main())
