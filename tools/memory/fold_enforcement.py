#!/usr/bin/env python3
"""A fold owed because a promoted rule failed again names an open issue
(harmonic-forge#2171), or the count that shows no gate is worth building
(harmonic-forge#2338).

The rule already exists, so sorting memory files changes nothing: the failure
needs a gate, and the gate needs an issue. `fold_due.py --record` asks this
module for the most common kind that no hook caught, and refuses until that
kind has one of the two. A kind is the `tool` and `class` a record carries.

Imported only by `--record`: the check that says a fold is owed makes no
network call and must not depend on this file.
"""
from __future__ import annotations

import sys
import tomllib
from pathlib import Path
from typing import NamedTuple

_HERE = Path(__file__).resolve().parent
REGISTRY = _HERE.parent / "rules" / "registry.toml"
#: Fewer events than this is not a repeated failure.
THRESHOLD = 2


class Kind(NamedTuple):
    rule: str
    tool: str
    cls: str
    count: int

    @property
    def name(self) -> str:
        return f"{self.tool}/{self.cls}"


def promoted_rules(path: Path = REGISTRY) -> set[str]:
    """Every rule id in the registry. Raises when it cannot be read."""
    rows = tomllib.loads(path.read_text(encoding="utf-8"))["rule"]
    return {str(row["id"]) for row in rows}


def required(events: dict[str, dict], registry: set[str]) -> Kind | None:
    """The most common kind that no hook caught among the promoted rules that failed
    again, or None. `events` is `fold_due.failure_events`' result. A tie takes
    the name that sorts first."""
    from capture_failure import NO_TOOL, REASONING_CLASS
    found: list[Kind] = []
    for rule, units in events.items():
        if rule not in registry or len(units) < THRESHOLD:
            continue
        counts: dict[tuple[str, str], int] = {}
        for kinds in units.values():
            for kind in kinds:  # a set: one event counts once per kind
                counts[kind] = counts.get(kind, 0) + 1
        found += [Kind(rule, tool, cls, n) for (tool, cls), n in counts.items()
                  if tool and cls and (tool, cls) != (NO_TOOL, REASONING_CLASS) and n >= THRESHOLD]
    return min(found, key=lambda k: (-k.count, k.rule, k.tool, k.cls)) if found else None


def _read_issue(repo: str, number: int) -> tuple[str, str]:
    from ui_grant import read_target
    return read_target(repo, number)


def problem(kind: Kind, given: str | None, no_gate: str | None = None) -> str | None:
    """Why the fold cannot be recorded, or None when `given` names an open issue
    for `kind`, or `no_gate` a count that shows its gate is not worth building.
    `given` is `<tool>/<class>=<KEY>`, `no_gate` is `<tool>/<class>=<reason>`."""
    row = f"{kind.rule} failed again; its most common kind that no hook caught is {kind.name}, {kind.count} times"
    ask = (f"{row}. File an issue for a gate on it, or find the open one, then record with "
           f"--enforcement {kind.name}=<KEY>. Or, when a count shows that the gate is not worth "
           f"building, record with --no-gate '{kind.name}=<reason with that count>'")
    if no_gate is not None:
        name, _, reason = no_gate.partition("=")
        if name.strip() != kind.name:
            return f"--no-gate {no_gate!r} does not name that kind. {ask}"
        if not any(char.isdigit() for char in reason):
            return f"--no-gate {no_gate!r} must give the count behind its reason. {ask}"
        return None
    if not given:
        return ask
    name, equals, key = given.rpartition("=")
    if not equals or name.strip() != kind.name:
        return f"--enforcement {given!r} does not name that kind. {ask}"
    gh = str(_HERE.parent / "gh")
    if gh not in sys.path:
        sys.path.insert(0, gh)
    from imc_waiver import key_target
    target = key_target(key)
    if target is None:
        return f"{key.strip()!r} is not an issue key such as F1234. {ask}"
    verdict, detail = _read_issue(*target)
    if verdict != "open":
        return f"{key.strip()} is not an open issue ({verdict}: {detail}). {ask}"
    return None
