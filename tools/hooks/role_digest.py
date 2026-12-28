#!/usr/bin/env python3
"""SessionStart: the role's rule digest and the precheck card (harmonic-forge#1776).

A session starts with the protocol corpus pointed at and none of it read
(`compaction_marker.py` hands a compacted session a path list only). This hook
delivers the rule text a role must follow before its first tool call, as one
SessionStart `additionalContext`: the role's digest, a blank line, then the
precheck card.

Content (reforge epoch 2). Each digest is a hand-chosen, hand-ordered manifest
of R-ids under `rules/digests/` (`lane1.txt`, `lane2.txt`, `lane3.txt`,
`nolane.txt`, and `card.txt` in every role). Each listed rule is rendered
verbatim from its `tools/rules/registry.toml` `statement`, never truncated or
reworded, as `- <statement> (R-NNNN)`, with ` Exception: <ids>` appended from
`excepted_by`. The manifests are `.txt`, so no rule loader reads them.

Lane. `compaction_marker.resolve_lane` cross-checks `LANE` against the
payload's `cwd` (harmonic-forge#479): a `-lane2` checkout gets the Lane 2
digest whatever `LANE` says. Lane 1, 2 or 3 maps to its manifest; anything
else, unset included, gets `nolane.txt`, whose text opens with `NOLANE_LINE`.
A session with `LANE` set and no `LANE_AGENT` was not started by the launcher,
which exports both, so it gets the no-lane text and `STRAY_LANE_WARNING`, in any
folder (harmonic-forge#2219). A plain `claude` started from a launched lane's
shell inherits both variables and is not told apart.

Emits only when the SessionStart `source` is startup, clear or compact: a
resumed or forked session's transcript already holds the digest. A payload
with no `source`, an empty one or an unparseable one emits, so the hook can be
probed by hand.

A missing or unreadable manifest, card or registry, a malformed manifest line,
a registry row missing a field the renderer reads (or carrying the wrong type),
a registry id held by two rows, or an id the registry does not hold, prints
nothing on stdout and one stderr line naming the file (and the line or id,
newlines and control characters escaped); the hook exits 0 on every path,
an import-time failure included.
Output is never truncated at run time; a context that reaches 10,000
characters (only an uncommitted edit can) is still emitted, with one stderr
line naming the role file and the rule whose line holds character 10,000,
found by walking the lines in the order they are emitted. `test_role_digest.py` is the stop, through `overflow` (the 10,000
character cap) and `pin_drift` (each manifest pin is `pin_of` the row, so a
change to the source rule or to its `statement` fails the test until the slot
is re-checked).
"""
from __future__ import annotations

import hashlib
import json
import os
import re
import sys
import tomllib
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))

ROOT = Path(__file__).resolve().parents[2]
REGISTRY = ROOT / "tools" / "rules" / "registry.toml"
DIGESTS = ROOT / "rules" / "digests"
LIMIT = 10_000
CARD_LIMIT = 1_000
EMIT_SOURCES = frozenset({"startup", "clear", "compact"})
ROLE_FILES = {"1": "lane1.txt", "2": "lane2.txt", "3": "lane3.txt"}
NOLANE_FILE = "nolane.txt"
CARD_FILE = "card.txt"
MANIFEST_FILES = (*ROLE_FILES.values(), NOLANE_FILE, CARD_FILE)
_BODY = ": rules to follow before your first tool call (harmonic-forge#1776)"
HEADINGS = {
    "lane1.txt": "# Lane 1 digest" + _BODY,
    "lane2.txt": "# Lane 2 digest" + _BODY,
    "lane3.txt": "# Lane 3 digest" + _BODY,
    NOLANE_FILE: "# No-lane digest" + _BODY,
}
CARD_HEADING = "# Precheck card"
NOLANE_LINE = "No-lane session: forge's pieces are loaded, not enforced."
STRAY_LANE_WARNING = ("WARNING: LANE is set, but the lane launcher did not start this session, so it is "
                      "not a lane session. Start one with lane1, lane2 or lane3.")
MANIFEST_LINE = re.compile(r"^(R-\d{4}) ([0-9a-f]{8})$")


def one_line(text: str) -> str:
    """`text` with every newline and other non-printable character escaped, so a
    message that echoes file content stays one stderr line."""
    return "".join(c if c.isprintable() else repr(c)[1:-1] for c in text)


class Unreadable(Exception):
    """A manifest, card or registry that cannot be used; `path` names it, `detail` says why.
    The message is `one_line`: a detail may echo registry content (an id)."""

    def __init__(self, path: Path, detail: str | None = None):
        super().__init__(one_line(f"{path}" + (f": {detail}" if detail else "")))
        self.path = path
        self.detail = detail


def role_file(lane: str | None) -> str:
    return ROLE_FILES.get(lane or "", NOLANE_FILE)


def should_emit(payload: object) -> bool:
    """False only for a parsed dict payload whose `source` is present and not one we emit on."""
    if not isinstance(payload, dict) or "source" not in payload:
        return True
    return payload["source"] in EMIT_SOURCES


def parse(raw: str) -> object:
    try:
        return json.loads(raw)
    except ValueError:
        return None


def _row_problem(row: object) -> str | None:
    """Why a registry row cannot be rendered or pinned, else None. Checks every field
    `render_line` and `pin_of` read, so a bad row fails here, naming the registry."""
    if not isinstance(row, dict) or not isinstance(row.get("id"), str):
        return "a [[rule]] row has no string id"
    for field in ("statement", "text_sha"):
        if field not in row:
            return f"{row['id']}: {field} is missing"
        if not isinstance(row[field], str):
            return f"{row['id']}: {field} is not a string"
    exc = row.get("excepted_by")
    if exc is not None and not isinstance(exc, str) and not (
            isinstance(exc, list) and all(isinstance(x, str) for x in exc)):
        return f"{row['id']}: excepted_by is not a string or a list of strings"
    return None


def load_registry(path: Path = REGISTRY) -> dict[str, dict]:
    try:
        data = tomllib.loads(path.read_text(encoding="utf-8"))
        table = data["rule"]
        if not isinstance(table, list):
            raise TypeError("rule is not an array of tables")
    except (OSError, UnicodeError, ValueError, KeyError, TypeError) as exc:
        raise Unreadable(path) from exc
    rows = {}
    for row in table:
        problem = _row_problem(row)
        if problem:
            raise Unreadable(path, problem)
        if row["id"] in rows:
            raise Unreadable(path, f"{row['id']}: duplicate id")
        rows[row["id"]] = row
    return rows


def read_manifest(path: Path) -> list[tuple[str, str, int]]:
    """(id, pin, line number) per non-blank, non-`#` line; a malformed line raises."""
    try:
        text = path.read_text(encoding="utf-8")
    except (OSError, UnicodeError) as exc:
        raise Unreadable(path) from exc
    out = []
    for number, line in enumerate(text.splitlines(), 1):
        line = line.strip()
        if not line or line.startswith("#"):
            continue
        match = MANIFEST_LINE.match(line)
        if match is None:
            raise Unreadable(path, f"line {number} is not `R-NNNN <8 hex pin>`")
        out.append((match.group(1), match.group(2), number))
    return out


def exceptions(row: dict) -> list[str]:
    exc = row.get("excepted_by")
    if not exc:
        return []
    return [exc] if isinstance(exc, str) else list(exc)


def render_line(row: dict) -> str:
    line = f"- {row['statement']} ({row['id']})"
    ids = exceptions(row)
    if ids:
        line += " Exception: " + ", ".join(ids)
    return line


def pin_of(row: dict) -> str:
    """First 8 hex of sha256 over text_sha + newline + statement: drifts on either."""
    return hashlib.sha256((row["text_sha"] + "\n" + row["statement"]).encode("utf-8")).hexdigest()[:8]


def _block(heading: str, name: str, rows: dict[str, dict], digests: Path) -> list[tuple[str, str]]:
    """(label, line) per output line: the heading labelled with its manifest file name,
    then each rule line labelled with its id."""
    path = digests / name
    lines = [(name, heading)]
    for rid, _pin, _number in read_manifest(path):
        if rid not in rows:
            raise Unreadable(path, f"{rid} is not in the registry")
        lines.append((rid, render_line(rows[rid])))
    return lines


def card(rows: dict[str, dict], digests: Path = DIGESTS) -> str:
    return "\n".join(line for _label, line in _block(CARD_HEADING, CARD_FILE, rows, digests))


def lines_of(lane: str | None, rows: dict[str, dict], digests: Path = DIGESTS,
             stray: bool = False) -> list[tuple[str, str]]:
    """Every (label, line) of the context in emitted order: the no-lane opening, heading +
    rule lines, blank line, card heading + card lines. `context` joins these and `overflow`
    walks them, so the id `overflow` names is always the line that holds character LIMIT."""
    name = role_file(lane)
    opening = [NOLANE_LINE, *([STRAY_LANE_WARNING] if stray else [])] if name == NOLANE_FILE else []
    return ([(name, line) for line in opening]
            + _block(HEADINGS[name], name, rows, digests) + [(CARD_FILE, "")]
            + _block(CARD_HEADING, CARD_FILE, rows, digests))


def context(lane: str | None, rows: dict[str, dict], digests: Path = DIGESTS, stray: bool = False) -> str:
    """The lines of `lines_of`, joined."""
    return "\n".join(line for _label, line in lines_of(lane, rows, digests, stray))


def pin_drift(rows: dict[str, dict], digests: Path = DIGESTS) -> list[str]:
    """One message per manifest line whose id is unknown or whose pin is not pin_of(row)."""
    problems = []
    for name in MANIFEST_FILES:
        for rid, pin, number in read_manifest(digests / name):
            where = f"rules/digests/{name}:{number}"
            if rid not in rows:
                problems.append(f"{where}: {rid} is not in the registry")
                continue
            now = pin_of(rows[rid])
            if pin != now:
                problems.append(f"{where}: {rid} pinned @ {pin}, pin is now @ {now}: re-check the slot "
                                "(re-read the rule, confirm it still belongs in this role's digest, "
                                "update the pin)")
    return problems


def overflow(lane: str | None, rows: dict[str, dict], digests: Path = DIGESTS,
             stray: bool = False) -> str | None:
    """The label of the first line, in emitted order, that takes the context to LIMIT or
    more characters (a rule id, or a manifest file name for a heading or the blank line
    before the card), else None. Walks `lines_of`, the sequence `context` joins."""
    total = 0
    for index, (label, line) in enumerate(lines_of(lane, rows, digests, stray)):
        total += len(line) + (1 if index else 0)
        if total >= LIMIT:
            return label
    return None


def main() -> int:
    try:
        try:
            raw = sys.stdin.read()
        except (OSError, ValueError):
            raw = ""
        payload = parse(raw)
        if not should_emit(payload):
            return 0
        cwd = payload.get("cwd") if isinstance(payload, dict) else None
        # Imported here, not at module level: compaction_marker does work at import
        # (MARKER_DIR from tempfile.gettempdir()), and a failure there must reach the
        # catch-all below, not escape as a traceback (AC5).
        from compaction_marker import lane_of, resolve_lane
        env = dict(os.environ)
        lane, _ = resolve_lane(env, cwd if isinstance(cwd, str) and cwd else os.getcwd())
        stray = lane_of(env) != "unknown" and not env.get("LANE_AGENT")
        if stray:
            lane = None
        try:
            rows = load_registry()
            text = context(lane, rows, stray=stray)
        except Unreadable as exc:
            print(f"role_digest: cannot read {exc}: no digest emitted", file=sys.stderr)
            return 0
        if len(text) >= LIMIT:
            # Operator ruling 2026-12-09 ("1 y"): the build test is the stop, and a
            # run-time overflow (an uncommitted edit) still says which rule did it.
            print(f"role_digest: {role_file(lane)} reaches {len(text)} characters (cap {LIMIT}) at "
                  f"{overflow(lane, rows, stray=stray)}: Claude Code will show a 2,000-character preview",
                  file=sys.stderr)
        print(json.dumps({"hookSpecificOutput": {"hookEventName": "SessionStart",
                                                 "additionalContext": text}}))
    except Exception as exc:  # noqa: BLE001 - a SessionStart reminder never fails a session start
        print(f"role_digest: {type(exc).__name__}: no digest emitted", file=sys.stderr)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
