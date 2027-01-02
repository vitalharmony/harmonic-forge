#!/usr/bin/env python3
"""The piece manifests (harmonic-forge#2217): load and validate.

A piece is one thing forge puts in a repo or a session: a hook, a rule, a skill,
start text and so on. Each side declares its pieces in one TOML file:
`pieces.core.toml`, `pieces.operator.toml`, and later one per module, in the
same format. No manifest names a repo.
`tools/onboard/sync_pieces.py` writes some of them into repos (harmonic-forge#2218).

    pieces.py validate    fields, files, names that are unique and never reused,
                          no undeclared file in a piece folder, and the start-text totals

Top level: `schema = 1`, `side` ("core", "operator" or "module:<name>"), one
`[[piece]]` per piece, one `[[retired]]` per removed piece, one `[[not_piece]]`
per file or glob in a piece folder that is not a piece, and `[versions]` in a
module manifest only. `FIELDS` below lists the fields of a piece; a boolean that
is absent is false. A `hook` piece has one `[[piece.wiring]]` per registration in
its side's lane hook list, or in the list that `list` names when no lane list holds
the hook. A `permission` piece has `ask` or `deny`, the rules it holds.

A retired hook keeps a script that does nothing, named by `file` on its [[retired]]
entry, for one release: a running session still calls it, and a script that is gone
refuses the call. The next release removes both. Nothing here can tell a retired hook
from another retired piece, so `file` is optional and the reviewer checks it.

Size analysis: it has one responsibility, to say whether the manifests are valid and
complete. It is better kept together because every check reads the same field tables.
"""
from __future__ import annotations

import argparse
import datetime
import fnmatch
import re
import sys
import tomllib
from pathlib import Path

HERE = Path(__file__).resolve().parent
FORGE_ROOT = HERE.parents[1]
sys.path.insert(0, str(HERE))
import contracts

MANIFESTS = (HERE / "pieces.core.toml", HERE / "pieces.operator.toml")
PROJECTS = "projects.toml"
KINDS = ("hook", "word", "start-text", "rule", "skill", "agent", "task", "git-hook", "ci", "mod",
         "permission", "status-line")
LEVELS = ("protection", "standard", "optional")
#: Which hook list holds a registration. `lane`, the default, is the one of the piece's side.
LISTS = ("lane", "repo", "user", "agent", "codex")
#: Each direct child of these, and each `tools/*/mod`, is a piece of one of these kinds or is
#: listed as not one. Another kind (a hook's start text, say) does not declare the file.
PIECE_FOLDERS = {"tools/hooks": ("hook", "git-hook", "status-line"), "rules": ("rule",), "rules/digests": (),
                 "skills": ("skill",), "agents": ("agent",), ".githooks": ("git-hook",),
                 ".github/workflows": ("ci",), "tools/*/mod": ("mod",)}
#: The most characters all start text may add up to, per session type (harmonic-forge#2203).
START_TEXT_TOTAL = {"lane": 20000, "no-lane": 18000}
_NAME = re.compile(r"[a-z0-9][a-z0-9_-]*")
_SIDE = re.compile(r"core|operator|module:[a-z0-9][a-z0-9_-]*")
_NEED = re.compile(r"(?:file|fact):(\S.*)")
_APPROVAL = re.compile(r"[A-Za-z0-9._/-]+#[0-9]+ comment [0-9]+")


def _matches(pattern: re.Pattern[str], value) -> bool:
    return isinstance(value, str) and pattern.fullmatch(value) is not None


def _count(value) -> bool:
    # A TOML boolean is a Python int, so the type is compared exactly.
    return type(value) is int and value >= 1


def _text(value) -> bool:
    return isinstance(value, str) and bool(value.strip())


#: value type -> (its test, what the message says it must be).
TYPES = {
    "text": (_text, "a non-empty string"),
    "bool": (lambda v: isinstance(v, bool), "true or false"),
    "count": (_count, "a whole number above 0"),
    "date": (lambda v: type(v) is datetime.date, "a date such as 2026-12-26"),
    "name": (lambda v: _matches(_NAME, v), "lowercase letters, digits, `-` and `_`"),
    "kind": (lambda v: v in KINDS, f"one of {', '.join(KINDS)}"),
    "level": (lambda v: v in LEVELS, f"one of {', '.join(LEVELS)}"),
    "list": (lambda v: v in LISTS, f"one of {', '.join(LISTS)}"),
    "needs": (lambda v: isinstance(v, list) and bool(v) and all(_matches(_NEED, n) for n in v),
              "a non-empty list of `file:<path>` or `fact:<name>` strings"),
    "names": (lambda v: isinstance(v, list) and bool(v) and all(_text(n) for n in v),
              "a non-empty list of strings"),
    "approval": (lambda v: _matches(_APPROVAL, v), "an issue and comment, such as `<repo>#12 comment 345`"),
    "tables": (lambda v: isinstance(v, list) and bool(v) and all(isinstance(t, dict) for t in v),
               "a non-empty array of tables ([[piece.wiring]])"),
}
#: field -> (value type, required).
FIELDS = {
    "name": ("name", True), "kind": ("kind", True), "file": ("text", True), "level": ("level", True),
    "codex": ("bool", True),
    "lane_only": ("text", False), "needs": ("needs", False), "machine_wide": ("bool", False),
    "committed": ("bool", False), "learning": ("bool", False), "events": ("names", False),
    "max_chars": ("count", False), "allows_on_crash": ("text", False), "approval": ("approval", False),
    "wiring": ("tables", False), "ask": ("names", False), "deny": ("names", False),
}
WIRING_FIELDS = {
    "event": ("text", True), "order": ("count", True), "guarded": ("bool", True),
    "matcher": ("text", False), "timeout": ("count", False), "list": ("list", False),
}
NOT_PIECE_FIELDS = {"files": ("text", True), "reason": ("text", True)}
RETIRED_FIELDS = {"name": ("name", True), "date": ("date", True), "approval": ("approval", False),
                  "file": ("text", False)}
VERSION_FIELDS = {"module": ("text", True), "forge_min": ("text", True), "data": ("text", True)}
TOP_FIELDS = ("schema", "side", "piece", "retired", "not_piece", "versions")


class ManifestError(ValueError):
    """A manifest that cannot be read at all."""


def _one_line(text: str) -> str:
    """`text` with newlines and other non-printable characters escaped."""
    return "".join(c if c.isprintable() else repr(c)[1:-1] for c in text)


def load(path: Path) -> dict:
    # ValueError covers bad TOML, bad UTF-8 and a number too long to read.
    try:
        return tomllib.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError, RecursionError) as exc:
        raise ManifestError(_one_line(f"{path.name}: cannot read: {exc}")) from exc


def _tables(value) -> list[dict] | None:
    """The array of tables `value` holds, or None when it is something else."""
    return value if isinstance(value, list) and all(isinstance(t, dict) for t in value) else None


def _registered(root: Path) -> set[str]:
    """Every `name` and `repo` in the root's projects.toml, and each repo without its
    owner, in lower case."""
    projects = _tables(load(root / PROJECTS).get("project", []))
    if projects is None:
        raise ManifestError(f"{PROJECTS}: `project` must be an array of tables ([[project]])")
    named = {p[key].casefold() for p in projects for key in ("name", "repo") if _text(p.get(key))}
    return named | {n.rpartition("/")[2] for n in named}


def _unknown(table: dict, allowed, label: str) -> list[str]:
    unknown = sorted(set(table) - set(allowed))
    return [f"{label}: unknown field(s) {', '.join(unknown)}"] if unknown else []


def _field_problems(table: dict, fields: dict, label: str) -> list[str]:
    found = _unknown(table, fields, label)
    for field, (kind, required) in fields.items():
        test, want = TYPES[kind]
        if field not in table:
            if required:
                found.append(f"{label}: missing required field `{field}`")
        elif not test(table[field]):
            found.append(f"{label}: `{field}` must be {want}")
    return found


def _file_problem(ref: str, root: Path) -> str | None:
    if ":" in ref or ref != ref.strip():
        return f"`{ref}` must be a plain path"
    try:
        return contracts.link_problem(ref, root, "file")
    except (OSError, ValueError, RuntimeError):  # a null byte, an over-long name, a link loop
        return f"`{ref}` is not a usable path"


def _piece_problems(piece: dict, label: str, root: Path) -> list[str]:
    """What is wrong with one piece, read alone."""
    found = _field_problems(piece, FIELDS, label)
    if _text(piece.get("file")):
        problem = _file_problem(piece["file"], root)
        if problem:
            found.append(f"{label}: {problem}")
    kind = piece.get("kind")
    for field, owner in (("max_chars", "start-text"), ("wiring", "hook")):
        # A hook that Codex alone may run can be recorded with no registration.
        recorded_only = field == "wiring" and piece.get("codex") is True
        if kind == owner and field not in piece and not recorded_only:
            found.append(f"{label}: a {owner} piece needs `{field}`")
        elif kind != owner and field in piece:
            found.append(f"{label}: `{field}` is for a {owner} piece only")
    rules = [field for field in ("ask", "deny") if field in piece]
    if kind == "permission" and len(rules) != 1:
        found.append(f"{label}: a permission piece needs exactly one of `ask` and `deny`")
    elif kind != "permission" and rules:
        found.append(f"{label}: `{rules[0]}` is for a permission piece only")
    if "allows_on_crash" in piece and piece.get("level") != "protection":
        found.append(f"{label}: `allows_on_crash` is for a protection only")
    for number, wiring in enumerate(_tables(piece.get("wiring")) or [], 1):
        found += _field_problems(wiring, WIRING_FIELDS, f"{label}: wiring {number}")
    return found


def _top_problems(data: dict, file: str) -> list[str]:
    """What is wrong with a manifest outside its entries."""
    found = _unknown(data, TOP_FIELDS, file)
    if not (type(data.get("schema")) is int and data["schema"] == 1):
        found.append(f"{file}: `schema` must be 1")
    side = data.get("side")
    if not _matches(_SIDE, side):
        found.append(f"{file}: `side` must be core, operator or module:<name>")
    elif side.startswith("module:"):
        if not isinstance(data.get("versions"), dict):
            found.append(f"{file}: a module manifest needs a [versions] table")
        else:
            found += _field_problems(data["versions"], VERSION_FIELDS, f"{file}: versions")
    elif "versions" in data:
        found.append(f"{file}: [versions] is for a module manifest only")
    if _tables(data.get("piece")) is None:
        found.append(f"{file}: `piece` must be an array of tables ([[piece]])")
    elif not data["piece"] and side != "operator":
        found.append(f"{file}: no pieces; only the operator manifest may be empty")
    for key in ("retired", "not_piece"):
        if _tables(data.get(key, [])) is None:
            found.append(f"{file}: `{key}` must be an array of tables ([[{key}]])")
    return found


def problems(manifests: dict[str, dict], root: Path = FORGE_ROOT) -> list[str]:
    """Every reason the manifests (file name -> its data) are not valid together,
    one line each; empty when they are."""
    found: list[str] = []
    try:
        registered = _registered(root)
    except ManifestError as exc:
        found.append(str(exc))
        registered = set()
    pieces, retired = [], []  # (label, manifest side, entry)
    for file, data in manifests.items():
        found += _top_problems(data, file)
        for number, entry in enumerate(_tables(data.get("not_piece")) or [], 1):
            found += _field_problems(entry, NOT_PIECE_FIELDS, f"{file}: not_piece {number}")
        for key, rows in (("piece", pieces), ("retired", retired)):
            for number, entry in enumerate(_tables(data.get(key)) or [], 1):
                name = entry.get("name") if _text(entry.get("name")) else f"{key} {number}"
                rows.append((f"{file}: {name}", data.get("side"), entry))

    retired_names = {e["name"] for _label, _side, e in retired if _text(e.get("name"))}
    dated: dict[str, str] = {}
    for label, _side, entry in retired:
        found += _field_problems(entry, RETIRED_FIELDS, label)
        if _text(entry.get("file")) and (problem := _file_problem(entry["file"], root)):
            found.append(f"{label}: {problem}")
        if _text(entry.get("name")):
            if entry["name"] in dated:
                found.append(f"{label}: retired twice, also {dated[entry['name']]}")
            dated.setdefault(entry["name"], label)
    names: dict[str, str] = {}
    orders: dict[tuple, str] = {}
    for label, side, piece in pieces:
        found += _piece_problems(piece, label, root)
        name = piece.get("name")
        if _text(name):
            if name in names:
                found.append(f"{label}: duplicate name, also {names[name]}")
            names.setdefault(name, label)
            if name in retired_names:
                found.append(f"{label}: a retired name is never reused")
        for wiring in _tables(piece.get("wiring")) or []:
            event, order, where = wiring.get("event"), wiring.get("order"), wiring.get("list", "lane")
            if _text(event) and _count(order) and isinstance(side, str) and _text(where):
                place = (side, where, event, order)
                if place in orders:
                    found.append(f"{label}: its `order` in {event} is taken by {orders[place]}")
                orders.setdefault(place, label)
    for label, _side, entry in pieces + retired:
        needs = entry.get("needs") if isinstance(entry.get("needs"), list) else []
        values = [("name", entry.get("name"))] + [("needs", n) for n in needs]
        for field, value in values:
            if isinstance(value, str) and {v.strip().casefold() for v in (value, value.partition(":")[2])} & registered:
                found.append(f"{label}: `{field}` names a registered repo; no manifest names one")
    return [_one_line(p) for p in found]


def _entries(manifests: dict[str, dict], key: str) -> list[dict]:
    return [entry for data in manifests.values() for entry in _tables(data.get(key)) or []]


def _units(root: Path) -> dict[str, tuple]:
    """Every path that must be a piece or be listed as not one, with the kinds that may
    declare it. A skill or a mod is delivered as a folder, so the folder is the unit and
    not each file in it. A folder that holds only Python's cache is what git leaves behind;
    one that holds a link is a piece, whatever the link leads to."""
    found = {}
    for folder, kinds in PIECE_FOLDERS.items():
        for path in root.glob(folder if folder.endswith("/mod") else f"{folder}/*"):
            if path.is_dir() and not any((f.is_file() or f.is_symlink()) and "__pycache__" not in f.parts
                                         for f in path.rglob("*")):
                continue
            found[path.relative_to(root).as_posix()] = kinds
    return {unit: found[unit] for unit in sorted(set(found) - set(PIECE_FOLDERS))}


def undeclared(manifests: dict[str, dict], root: Path = FORGE_ROOT) -> list[str]:
    """Each path in a piece folder that no entry covers, and each `[[not_piece]]` that
    matches nothing or a declared piece. Apart from `problems`, which stops a sync:
    a stray file in the forge checkout must not."""
    files = [(p["file"], p.get("kind")) for p in _entries(manifests, "piece") if _text(p.get("file"))]
    units = _units(root)
    declared = {u for u, kinds in units.items()
                if any(kind in kinds and (f == u or f.startswith(f"{u}/")) for f, kind in files)}
    declared |= units.keys() & {e["file"] for e in _entries(manifests, "retired") if _text(e.get("file"))}
    found, listed = [], set()
    for entry in _entries(manifests, "not_piece"):
        if not _text(entry.get("files")):
            continue  # `problems` names it
        matched = {u for u in units if fnmatch.fnmatchcase(u, entry["files"])}
        if not matched:
            found.append(f"not_piece `{entry['files']}` matches nothing in a piece folder")
        for unit in sorted(matched & declared):
            found.append(f"not_piece `{entry['files']}` matches {unit}, which a piece declares")
        listed |= matched
    for unit in units:
        if unit not in declared | listed:
            found.append(f"{unit}: undeclared; give it a [[piece]], or a [[not_piece]] with a reason")
    return [_one_line(p) for p in found]


def over_total(manifests: dict[str, dict]) -> list[str]:
    """Each session type whose start texts are allowed to add up to too much."""
    texts = [p for p in _entries(manifests, "piece")
             if p.get("kind") == "start-text" and _count(p.get("max_chars"))]
    sums = {"lane": sum(p["max_chars"] for p in texts),
            "no-lane": sum(p["max_chars"] for p in texts if "lane_only" not in p)}
    return [f"start text for a {session} session may reach {sums[session]} characters; the total is {total}"
            for session, total in START_TEXT_TOTAL.items() if sums[session] > total]


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("command", choices=("validate",))
    parser.parse_args(argv)
    manifests: dict[str, dict] = {}
    errors: list[str] = []
    for path in MANIFESTS:
        try:
            manifests[path.name] = load(path)
        except ManifestError as exc:
            errors.append(str(exc))
    unread = bool(errors)
    errors += problems(manifests)
    if not unread:  # an unreadable manifest would make each of its files look undeclared
        errors += undeclared(manifests) + over_total(manifests)
    if errors:
        print("\n".join(f"pieces: {e}" for e in errors), file=sys.stderr)
        return 1
    print(f"pieces: {sum(len(m['piece']) for m in manifests.values())} entries valid")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
