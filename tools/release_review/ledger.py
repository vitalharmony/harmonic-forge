"""The release review's ledger: read, check, carry decisions, diff (harmonic-forge#1788).

A machine ledger has `schema: 1`. The by-hand ones made before this tool hold
`{repo, sha, tag, review_date, measures}`: their SHA can bound a range, and
they are never a baseline for the diff.
"""
from __future__ import annotations

import json
import re
from collections.abc import Callable
from dataclasses import dataclass
from pathlib import Path

HERE = Path(__file__).resolve().parent
SCHEMA_FILE = HERE / "ledger.schema.json"
LEDGER, DIFF = "ledger.json", "diff.json"
HOST = "host"
#: The one measurement of a row this run did not find, kept for its decision.
KEPT = "not in this run"
KINDS = ("issue", "area", "rule", "dependency", "state", "script", "review", "code", "work", "check")
#: A check that caught nothing in this many releases goes to the operator.
QUIET_RELEASES = 3

_TYPES = {"object": dict, "array": list, "string": str, "null": type(None),
          "integer": int, "number": (int, float)}


class LedgerError(ValueError):
    """A ledger, or a thresholds file, that cannot be used."""


def _is(value: object, name: str) -> bool:
    if isinstance(value, bool):  # a bool is an int in Python, never a count here
        return False
    return isinstance(value, _TYPES[name])


def schema_error(value: object, spec: dict, at: str = "ledger") -> str | None:
    """The first mismatch, for the JSON Schema words the schema file uses."""
    names = spec.get("type", [])
    names = [names] if isinstance(names, str) else names
    if names and not any(_is(value, name) for name in names):
        return f"{at} must be {' or '.join(names)}"
    if "enum" in spec and value not in spec["enum"]:
        return f"{at} must be one of {', '.join(map(str, spec['enum']))}"
    if isinstance(value, str) and "pattern" in spec and not re.search(spec["pattern"], value):
        return f"{at} has an invalid value"
    if isinstance(value, list) and "items" in spec:
        if len(value) < spec.get("minItems", 0):
            return f"{at} is empty"
        for index, item in enumerate(value):
            if error := schema_error(item, spec["items"], f"{at}[{index}]"):
                return error
    if isinstance(value, dict) and "properties" in spec:
        for key in spec.get("required", []):
            if key not in value:
                return f"{at} has no {key!r}"
        for key, item in value.items():
            known = spec["properties"].get(key, spec.get("additionalProperties"))
            if known is None:
                return f"{at} has an unknown key {key!r}"
            if error := schema_error(item, known, f"{at}.{key}"):
                return error
    return None


def check(ledger: object) -> None:
    """Raise unless `ledger` fits the schema and no row id repeats."""
    if error := schema_error(ledger, json.loads(SCHEMA_FILE.read_text(encoding="utf-8"))):
        raise LedgerError(error)
    seen: set[str] = set()
    for row in ledger["rows"]:
        if row["id"] in seen:
            raise LedgerError(f"row id {row['id']!r} is given twice")
        seen.add(row["id"])


@dataclass
class Past:
    """One earlier ledger. `rows` is None for a by-hand one."""
    folder: str
    repos: list[dict]
    rows: list[dict] | None


def load_past(root: Path, skip: str) -> list[Past]:
    """Every ledger under `root` but the one in folder `skip`. A run's own work
    folder starts with a dot, and one left by a killed run is no review."""
    found = []
    for path in sorted(root.glob(f"[!.]*/{LEDGER}")):
        if path.parent.name == skip:
            continue
        try:
            data = json.loads(path.read_text(encoding="utf-8"))
        except (OSError, ValueError) as exc:
            raise LedgerError(f"cannot read {path}: {exc}") from None
        if isinstance(data, dict) and data.get("schema") == 1:
            try:
                check(data)
            except LedgerError as exc:
                raise LedgerError(f"{path}: {exc}") from None
            found.append(Past(path.parent.name, data["repos"], data["rows"]))
        elif isinstance(data, dict) and all(
                isinstance(data.get(key), str) for key in ("repo", "sha", "review_date")):
            if not re.match(r"\d{4}-\d\d-\d\d", data["review_date"]):  # it is sorted as text
                raise LedgerError(f"{path}: review_date {data['review_date']!r} must start YYYY-MM-DD")
            found.append(Past(path.parent.name, [data], None))
        else:
            raise LedgerError(f"{path}: neither a machine ledger nor a by-hand one")
    return found


def newest(past: list[Past], repo: str | None, usable: Callable[[dict], bool] = lambda entry: True,
           machine: bool = False) -> tuple[Past, dict] | None:
    """The newest ledger covering `repo` (any repo for None), with its entry.
    `review_date` is a UTC time, or a by-hand ledger's day, which sorts before it."""
    hits = [(one, entry) for one in past if one.rows is not None or not machine
            for entry in one.repos if repo in (None, entry["repo"]) and usable(entry)]
    return max(hits, key=lambda hit: hit[1]["review_date"], default=None)


def rows_of(past: Past | None, repo: str) -> list[dict] | None:
    return None if past is None or past.rows is None else [r for r in past.rows if r["repo"] == repo]


def unavailable_kind(row: dict) -> bool:
    """A row that stands for its whole kind."""
    return (row["id"] == f"{row['kind']}:{row['repo']}"
            and row["measurements"].get("unavailable", KEPT) != KEPT)


def carry(rows: list[dict], previous: list[dict] | None) -> None:
    """Copy each row's earlier decision forward. The newest ledger holds every
    decision: a decided row this run did not find is kept until its decision is
    closed, and while its kind is unavailable a closed one is kept too."""
    decided = {row["id"]: row for row in previous or [] if row["last_decision"]}
    unread = {row["kind"] for row in rows if unavailable_kind(row)}
    for row in rows:
        if row["id"] in decided:
            row["last_decision"] = decided.pop(row["id"])["last_decision"]
    rows += [{**row, "measurements": {"unavailable": KEPT}} for row in decided.values()
             if row["last_decision"]["status"] == "open" or row["kind"] in unread]


def flatten_thresholds(table: object) -> dict[str, float]:
    """`{"<kind>.<measurement>": limit}` from `[release_review]`, whose dotted
    keys TOML nests unless they are quoted."""
    if not isinstance(table, dict):
        raise LedgerError("the thresholds file has no [release_review] table")
    flat: dict[str, object] = {}
    for key, value in table.items():
        if isinstance(value, dict):
            flat.update({f"{key}.{inner}": limit for inner, limit in value.items()})
        else:
            flat[key] = value
    for key, limit in flat.items():
        if key.partition(".")[0] not in KINDS or not key.partition(".")[2] or not _is(limit, "number"):
            raise LedgerError(f"threshold {key!r} must be <kind>.<measurement> = <number>")
    return flat


def _crossed(old: dict[str, dict], new: dict[str, dict], limits: dict[str, float]) -> list[dict]:
    found = []
    for name, limit in sorted(limits.items()):
        kind, _, measurement = name.partition(".")
        for row_id in sorted(old.keys() & new.keys()):
            before = old[row_id]["measurements"].get(measurement)
            after = new[row_id]["measurements"].get(measurement)
            if (new[row_id]["kind"] == kind and _is(before, "number") and _is(after, "number")
                    and before <= limit < after):
                found.append({"id": row_id, "measurement": measurement,
                              "previous": before, "current": after, "limit": limit})
    return found


def _rose(rows: list[dict]) -> list[dict]:
    """The code numbers above the last review's, with the files behind each."""
    return [{"id": row["id"], **{key: row["measurements"].get(key) for key in
                                 ("count", "change", "rises_in_a_row", "files")}}
            for row in rows if row["kind"] == "code" and _is(change := row["measurements"].get("change"), "number")
            and change > 0]


def _quiet(rows: list[dict]) -> list[str]:
    """The checks that caught nothing in `QUIET_RELEASES`. One this run could not count is left out."""
    return sorted(row["id"] for row in rows if row["kind"] == "check" and _is(row["measurements"].get("caught"), "number")
                  and row["measurements"]["quiet_releases"] >= QUIET_RELEASES)


def diff_rows(rows: list[dict], previous: list[dict] | None, limits: dict[str, float]) -> dict:
    """The six lists for one repo, or the baseline marker when it has no
    earlier machine ledger."""
    if previous is None:
        return {"baseline": True, "reason": "no earlier machine ledger covers it"}
    gone = {row["kind"] for row in [*rows, *previous] if unavailable_kind(row)}
    new, old = ({row["id"]: row for row in side if row["kind"] not in gone
                 and row["measurements"].get("unavailable") != KEPT} for side in (rows, previous))
    open_ids = {row["id"] for row in rows if (row["last_decision"] or {}).get("status") == "open"}
    return {"new": sorted(new.keys() - old.keys()), "removed": sorted(old.keys() - new.keys()),
            "crossed": _crossed(old, new, limits), "open": sorted(open_ids),
            "rose": _rose(rows), "quiet": _quiet(rows)}
