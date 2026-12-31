#!/usr/bin/env python3
"""The review's decline ledger, and closing a decision (harmonic-forge#1789).

    cuts.py decline --folder <review> --id <kind:target> --repo <slug|host> --verdict <v> --change <line>
    cuts.py lapse   (the same arguments: a proposal nobody answered)
    cuts.py reopen  --folder <review> --id <kind:target> --repo <slug|host>
    cuts.py settle  --folder <review> --id <kind:target> --repo <slug|host> --verdict <v> --status open|closed

`cuts.json` sits beside `ledger.json` and is the record; `cuts.md` is written
from it for people. There is one entry per target, and a proposal is compared
with it by its verdict, never by its text, which is written anew each release.
A declined entry outlives a later lapse, and `settle` ends one that is not
permanent.

Record answers one at a time, and never while `mise run release-review` is
running: nothing here locks the files.

Exit 0 written, 2 refused.
"""
from __future__ import annotations

import argparse
import datetime
import json
import math
import os
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
import ledger

CUTS, NOTES = "cuts.json", "cuts.md"
VERDICTS = ("keep", "fix", "adopt", "borrow", "retire")
#: The decline after which a target is not proposed again until the operator reopens it.
PERMANENT_AT = 2
NO_REASON = "no reason given"
REVISIT = "its signal doubles, or a different verdict is proposed"
_ENTRY = {
    "type": "object",
    "required": ["id", "repo", "verdict", "change", "date", "reason", "signal", "status", "times",
                 "permanent", "revisit"],
    "properties": {
        "id": {"type": "string", "pattern": r"^[a-z]+:\S"},
        "repo": {"type": "string", "pattern": rf"^({ledger.HOST}|[^/\s]+/[^/\s]+)$"},
        "verdict": {"type": "string", "enum": list(VERDICTS)},
        "change": {"type": "string"},
        "date": {"type": "string", "pattern": r"^\d{4}-\d{2}-\d{2}T"},
        "reason": {"type": "string"},
        "signal": {"type": ["number", "null"]},
        "status": {"type": "string", "enum": ["declined", "lapsed"]},
        "times": {"type": "integer"},
        "permanent": {},  # a boolean, which the schema reader has no word for: `check` tests it
        "revisit": {"type": "string"}}}
_SCHEMA = {"type": "object", "required": ["schema", "entries"],
           "properties": {"schema": {"type": "integer", "enum": [1]}, "entries": {"type": "array", "items": _ENTRY}}}


def check(document: object) -> None:
    if error := ledger.schema_error(document, _SCHEMA, "cuts"):
        raise ledger.LedgerError(error)
    seen = set()
    for entry in document["entries"]:
        key = (entry["id"], entry["repo"])
        if not isinstance(entry["permanent"], bool) or key in seen:
            raise ledger.LedgerError(f"cuts entry {key} is given twice, or its 'permanent' is not true or false")
        seen.add(key)


def load(folder: Path) -> list[dict]:
    """The entries beside a review; none when it has no file."""
    path = folder / CUTS
    try:
        document = json.loads(path.read_text(encoding="utf-8"))
        check(document)
    except FileNotFoundError:
        return []
    except (OSError, ValueError) as exc:
        raise ledger.LedgerError(f"cannot read {path}: {exc}") from None
    return document["entries"]


def one_line(text: str) -> str:
    return " ".join(text.split())


def _notes(entries: list[dict]) -> str:
    lines = ["# Not being done, and why", "", f"Written from `{CUTS}`; an edit here is lost.", ""]
    for entry in sorted(entries, key=lambda e: (e["repo"], e["id"])):
        state = "permanent until the operator reopens it" if entry["permanent"] else entry["status"]
        signal = "none" if entry["signal"] is None else entry["signal"]
        lines += [f"- **{entry['id']}** ({entry['repo']}): {entry['verdict']}, {entry['change']}",
                  f"  - {state}, {entry['date'][:10]}, declined {entry['times']} times, signal {signal}",
                  f"  - Why: {entry['reason']}", f"  - Revisit when: {entry['revisit']}"]
    return "\n".join(lines) + "\n"


def _replace(path: Path, text: str) -> None:
    part = path.with_name(f".{path.name}.part")
    part.write_text(text, encoding="utf-8")
    os.replace(part, path)


def save(folder: Path, entries: list[dict]) -> None:
    document = {"schema": 1, "entries": entries}
    check(document)
    _replace(folder / CUTS, json.dumps(document, indent=1) + "\n")
    _replace(folder / NOTES, _notes(entries))


def find(entries: list[dict], row_id: str, repo: str) -> dict | None:
    return next((entry for entry in entries if (entry["id"], entry["repo"]) == (row_id, repo)), None)


def open_ids(entries: list[dict], repo: str, decided: list[str]) -> list[str]:
    """What a review shows as still open: the `decided` rows and these targets, less what is declined for good."""
    mine = {entry["id"]: entry["permanent"] for entry in entries if entry["repo"] == repo}
    return sorted(row_id for row_id in {*decided, *mine} if not mine.get(row_id))


def _doubled(old: object, new: object) -> bool:
    if not (ledger._is(old, "number") and ledger._is(new, "number")):
        return False
    return new >= 2 * old if old > 0 else new > 0


def admits(entry: dict | None, verdict: str, signal: float | None) -> bool:
    """May this proposal go to the operator again?"""
    if entry is None:
        return True
    if entry["permanent"]:
        return False
    return (entry["status"] == "lapsed" or entry["times"] == 0 or verdict != entry["verdict"]
            or _doubled(entry["signal"], signal))


def newest(folder: Path, repo: str | None = None) -> tuple[Path, str]:
    """The newest review beside `folder` (of `repo`, or of all), and its date. The newest of all holds the entries."""
    hit = ledger.newest(ledger.load_past(folder.parent, ""), repo, machine=True)
    if hit is None:
        raise ledger.LedgerError(f"no machine review{f' of {repo}' if repo else ''} is beside {folder}")
    return folder.parent / hit[0].folder, hit[1]["review_date"]


def _require_newest(folder: Path, repo: str | None) -> str:
    """Refuse a folder the next review will not read, and give its date."""
    held, date = newest(folder, repo)
    if held.name != folder.name:
        raise ledger.LedgerError(f"{folder} is not the newest review{f' of {repo}' if repo else ''}: use {held.name}")
    return date


def record(folder: Path, status: str, given: dict) -> dict:
    """Add or update the entry of one declined or lapsed proposal."""
    date = _require_newest(folder, None)
    entries = load(folder)
    entry = find(entries, given["id"], given["repo"])
    if entry is None:
        entry = {"times": 0, "permanent": False}
        entries.append(entry)
    if status == "lapsed" and entry["times"]:
        return entry  # the decline stands, and it admits again whatever it admitted this time
    same = entry["times"] and (entry["date"], entry["verdict"]) == (date, given["verdict"])
    entry.update(given, status=status, date=date)
    if status == "declined" and not same:  # the same answer again only corrects its words
        entry["times"] += 1
        entry["permanent"] = entry["times"] >= PERMANENT_AT
    save(folder, entries)
    return entry


def reopen(folder: Path, row_id: str, repo: str) -> dict:
    _require_newest(folder, None)
    entries = load(folder)
    entry = find(entries, row_id, repo)
    if entry is None:
        raise ledger.LedgerError(f"no entry for {row_id} in {repo}")
    entry.update(permanent=False, times=0)
    save(folder, entries)
    return entry


def settle(folder: Path, row_id: str, repo: str, verdict: str, status: str, today: str) -> None:
    """Record the operator's decision on a target. It ends an earlier decline or lapse of it."""
    path = folder / ledger.LEDGER
    _require_newest(folder, None if repo == ledger.HOST else repo)
    written = json.loads(path.read_text(encoding="utf-8"))
    row = next((row for row in written["rows"] if (row["id"], row["repo"]) == (row_id, repo)), None)
    held, _ = newest(folder)
    entries = load(held)
    entry = find(entries, row_id, repo)
    if row is None and entry is None:
        raise ledger.LedgerError(f"{path} has no row {row_id} of {repo}, and it was never declined or lapsed")
    if entry and entry["permanent"] and (status == "open" or row is None):
        raise ledger.LedgerError(f"{row_id} is declined for good: reopen it first")
    if row:
        row["last_decision"] = {"verdict": verdict, "status": status, "date": today}
        ledger.check(written)
        _replace(path, json.dumps(written, indent=1) + "\n")
    if entry and not entry["permanent"] and not (entry["times"] and verdict == "keep"):  # to keep it agrees with a decline
        entries.remove(entry)
        save(held, entries)


def _number(text: str) -> float:
    value = float(text)
    if not math.isfinite(value):
        raise ValueError(text)
    return int(value) if value.is_integer() else value


def _parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    commands = parser.add_subparsers(dest="command", required=True)
    for name in ("decline", "lapse", "reopen", "settle"):
        one = commands.add_parser(name)
        one.add_argument("--folder", type=Path, required=True, help="the review's folder")
        one.add_argument("--id", required=True, help="kind and target, as ledger ids are written")
        one.add_argument("--repo", required=True, help=f"owner/name, or {ledger.HOST}")
        if name != "reopen":
            one.add_argument("--verdict", required=True, choices=VERDICTS)
        if name == "settle":
            one.add_argument("--status", required=True, choices=("open", "closed"))
        if name in ("decline", "lapse"):
            one.add_argument("--change", required=True, type=one_line, help="the proposal, in one line")
            one.add_argument("--reason", default=NO_REASON, type=one_line)
            one.add_argument("--signal", type=_number, help="the measured number behind it")
            one.add_argument("--revisit", default=REVISIT, type=one_line)
    return parser


def main(argv: list[str] | None = None) -> int:
    args = _parser().parse_args(argv)
    folder, today = args.folder.expanduser().resolve(), datetime.datetime.now(datetime.UTC).date().isoformat()
    try:
        if args.command == "settle":
            settle(folder, args.id, args.repo, args.verdict, args.status, today)
            print(f"{args.id}: {args.verdict}, {args.status}")
            return 0
        if args.command == "reopen":
            entry = reopen(folder, args.id, args.repo)
        else:
            entry = record(folder, "declined" if args.command == "decline" else "lapsed",
                           {key: getattr(args, key) for key in
                            ("id", "repo", "verdict", "change", "reason", "signal", "revisit")})
    except (ledger.LedgerError, OSError) as exc:
        print(f"cuts: refused: {exc}", file=sys.stderr)
        return 2
    print(f"{entry['id']}: {entry['status']}, declined {entry['times']} times"
          f"{', permanent' if entry['permanent'] else ''}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
