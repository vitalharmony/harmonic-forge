#!/usr/bin/env python3
"""SessionStart: the role's rule digest and the precheck card (harmonic-forge#1776).

A session starts with the protocol corpus pointed at and none of it read
(`compaction_marker.py` hands a compacted session a path list only). This hook
delivers the rule text a role must follow before its first tool call: the
hand-written digest under `rules/digests/` for `LANE` 1, 2 or 3 (anything else,
unset included, gets `nolane.md`), then a blank line, then
`rules/digests/precheck-card.md`, as one SessionStart `additionalContext`.

Emits only when the SessionStart `source` is startup, clear or compact: a
resumed or forked session's transcript already holds the digest. A payload
with no `source`, an empty one or an unparseable one emits, so the hook can be
probed by hand.

A missing or unreadable digest file prints nothing on stdout and one stderr
line naming the file; the hook exits 0 on every path and never raises. A
SessionStart hook never fails a session start over a reminder.

Each digest rule line ends `(R-NNNN @ <first 8 hex of the registry text_sha>)`.
`pin_drift` compares every pin with `tools/rules/registry.toml`, so a rule
whose text changes fails `test_role_digest.py` until its line is re-read and
re-pinned.
"""
from __future__ import annotations

import json
import os
import re
import sys
from pathlib import Path

DIGESTS = Path(__file__).resolve().parents[2] / "rules" / "digests"
EMIT_SOURCES = frozenset({"startup", "clear", "compact"})
LANE_FILES = {"1": "lane1.md", "2": "lane2.md", "3": "lane3.md"}
NOLANE_FILE = "nolane.md"
CARD_FILE = "precheck-card.md"
RULE_LINE = re.compile(r"^- .+ \((R-\d{4}) @ ([0-9a-f]{8})\)$")


def digest_file(lane: str | None) -> str:
    return LANE_FILES.get(lane or "", NOLANE_FILE)


def should_emit(raw: str) -> bool:
    """False only for a parsed payload whose `source` is present and not one we emit on."""
    try:
        payload = json.loads(raw)
    except ValueError:
        return True
    if not isinstance(payload, dict) or "source" not in payload:
        return True
    return payload["source"] in EMIT_SOURCES


class Unreadable(Exception):
    """A digest file that is missing or cannot be read; `path` names it."""

    def __init__(self, path: Path):
        super().__init__(str(path))
        self.path = path


def _read(path: Path) -> str:
    try:
        return path.read_text(encoding="utf-8").rstrip("\n")
    except (OSError, UnicodeError) as exc:
        raise Unreadable(path) from exc


def context(lane: str | None, digests: Path = DIGESTS) -> str:
    """digest + blank line + card; `Unreadable` names the file that failed."""
    return _read(digests / digest_file(lane)) + "\n\n" + _read(digests / CARD_FILE)


def pin_drift(registry: dict, digests: Path = DIGESTS) -> list[str]:
    """One message per digest line whose R-id is not in the registry or whose pin
    is not the first 8 hex of that row's `text_sha`, and per non-rule line."""
    shas = {row["id"]: row.get("text_sha", "") for row in registry.get("rule", [])}
    problems = []
    for path in sorted(digests.glob("*.md")):
        if path.name == CARD_FILE:
            continue
        for number, line in enumerate(path.read_text(encoding="utf-8").splitlines(), 1):
            if not line.strip() or line.startswith("# "):
                continue
            match = RULE_LINE.match(line)
            if match is None:
                problems.append(f"rules/digests/{path.name}:{number}: not a rule line `- <sentence> (R-NNNN @ <8 hex>)`")
                continue
            rid, pin = match.groups()
            if rid not in shas:
                problems.append(f"rules/digests/{path.name}:{number}: {rid} is not in the registry")
            elif shas[rid][:8] != pin:
                problems.append(f"rules/digests/{path.name}:{number}: {rid} pinned @ {pin}, registry text_sha is now "
                                f"@ {shas[rid][:8]}: re-read the rule and update the line")
    return problems


def main() -> int:
    name = ""
    try:
        try:
            raw = sys.stdin.read()
        except (OSError, ValueError):
            raw = ""
        if not should_emit(raw):
            return 0
        lane = os.environ.get("LANE")
        name = digest_file(lane)
        try:
            text = context(lane)
        except Unreadable as exc:
            print(f"role_digest: cannot read {exc.path}: no digest emitted", file=sys.stderr)
            return 0
        print(json.dumps({"hookSpecificOutput": {"hookEventName": "SessionStart",
                                                 "additionalContext": text}}))
    except Exception as exc:  # noqa: BLE001 - a SessionStart reminder never fails a session start
        print(f"role_digest: {type(exc).__name__}: no digest emitted ({name or 'no file read'})",
              file=sys.stderr)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
