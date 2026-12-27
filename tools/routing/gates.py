"""harmonic-forge#1230 (semantic routing A1): the ordered hard-gate evaluator.

A route's path is 1 (full 3-lane), 2 (Tooling Exception) or 3 (the autonomous
runner). Path 1 is the strictest. Gates are evaluated in a fixed order and the
first match wins (map ticket 04, operator-approved 2026-10-28):

1. any repo that is not a home repo in projects.toml -> 1
2. product code under backend/ or frontend/, in every home repo but forge -> 1
3. an R-0371 authorization, declared by a hostile-author threat model -> 2, Tier
   deep, never 3
4. lane machinery (preclose_check.HIGH_BLAST_PATTERNS, imported) -> 2 at most
5. runner-eligible, as passed by the caller -> 3
6. the tooling-exception label (R-0226's operator scoping) -> 2
otherwise -> 1

A cross-repo change is gated per half and the strictest half wins. An empty
scope, or any half with no files, is path 1. A hostile-author threat model is
never path 3.

Every edge fails closed, and only canonical input reaches a looser gate:
inputs are normalized once (repo names lowercased, paths normalized, the threat
model's case and separators folded); any repo that is not home, bare, malformed
or spelled as a URL included, is path 1; a path that is absolute or climbs out of the
repo is path 1; the issue's own repo is gated as well as each half; and a
threat model that is set but not recognized is treated as hostile-author.
Runner eligibility is an input and is never computed here: it needs an existing
issue and a sandboxed preflight (te_queue.item_failures).
"""
from __future__ import annotations

import posixpath
import re
import sys
from dataclasses import dataclass, field, replace
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "gh"))
from preclose_check import HIGH_BLAST_PATTERNS  # noqa: E402

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "onboard"))
import manifest_scope  # noqa: E402

PRODUCT_PREFIXES = ("backend/", "frontend/")
TE_LABEL = "tooling-exception"
HOSTILE = "hostile-author"
GOOD_FAITH = "good-faith"


@dataclass(frozen=True)
class Route:
    path: int
    gate_id: str
    reason: str
    tier_floor: str | None = None
    #: The gate that set `tier_floor`, which may not be the gate that won.
    floor_gate: str | None = None


@dataclass
class Scope:
    #: the issue's own repo, full name
    repo: str
    #: repo full name -> repo-relative paths touched in that repo
    halves: dict[str, list[str]] = field(default_factory=dict)
    labels: list[str] = field(default_factory=list)
    threat_model: str | None = None
    runner_eligible: bool = False


def _lane_machinery(path: str) -> str | None:
    for pattern, why in HIGH_BLAST_PATTERNS:
        if pattern.search(path):
            return why
    return None


def _repo(name: str) -> str:
    return name.strip().lower()


def _path(path: str) -> str:
    path = path.strip()
    return posixpath.normpath(path) if path else path


#: `hostile-author`, alone or as the templated `hostile-author: <kind>`.
_HOSTILE_DECLARED = re.compile(r"hostile[-_ ]author(?![a-z0-9])", re.IGNORECASE)


def _threat(model: str | None) -> str | None:
    """None stays None; good-faith in any spelling is good-faith; anything
    else that is set reads as hostile-author."""
    if model is None:
        return None
    folded = model.strip().lower().replace("_", "-").replace(" ", "-")
    return GOOD_FAITH if folded == GOOD_FAITH else HOSTILE


def _foreign(repo: str) -> bool:
    """True for any repo that is not a home repo (`manifest_scope`), including a
    bare or malformed name and a URL that `home_project` would accept: only
    canonical input may reach a looser gate."""
    project = manifest_scope.home_project(repo)
    return project is None or project.repo != repo


def _is_forge(repo: str) -> bool:
    """False when forge cannot be told: its product folders are then path 1 too."""
    forge = manifest_scope.forge_project()
    return forge is not None and repo == forge.repo


def _outside_repo(path: str) -> bool:
    return path.startswith("/") or path == ".." or path.startswith("../")


def _gate_half(repo: str, paths: list[str], scope: Scope, threat: str | None) -> Route:
    if _foreign(repo):
        return Route(1, "cross-account", f"{repo} is not a home repo in projects.toml")
    outside = [p for p in paths if _outside_repo(p)]
    if outside:
        return Route(1, "non-canonical-path", f"{outside[0]} is not repo-relative")
    if not _is_forge(repo):
        product = [p for p in paths if p.startswith(PRODUCT_PREFIXES)]
        if product:
            return Route(1, "product", f"product code: {product[0]}")
    if threat == HOSTILE:
        return Route(2, "authorization", "hostile-author threat model: an R-0371 authorization")
    for path in paths:
        why = _lane_machinery(path)
        if why:
            return Route(2, "lane-machinery", f"{path}: {why}")
    if scope.runner_eligible:
        return Route(3, "runner", "runner-queue admission passed")
    if TE_LABEL in scope.labels:
        return Route(2, "te-label", "tooling-exception label (R-0226 operator scoping)")
    return Route(1, "default", "no gate matched")


def evaluate(scope: Scope) -> Route:
    """The route for `scope`, with the Tier floor its threat model sets.

    A floor is a property of the threat model over the whole scope and is
    independent of the path, so whichever gate returns first keeps it
    (harmonic-forge#1267 AC3). Only an explicit hostile-author declaration sets
    one: a floor cannot be removed, so unrecognized text, which `_threat` routes
    fail-closed, must not."""
    route = _strictest(scope)
    if _HOSTILE_DECLARED.match((scope.threat_model or "").strip()):
        return replace(route, tier_floor="deep", floor_gate="authorization")
    return route


def _strictest(scope: Scope) -> Route:
    """Each half gated alone; the strictest half wins."""
    issue_repo = _repo(scope.repo)
    if _foreign(issue_repo):
        return Route(1, "cross-account", f"{issue_repo} is not a home repo in projects.toml")
    if not scope.halves:
        return Route(1, "no-scope", "no declared file scope")
    halves: dict[str, list[str]] = {}
    for repo, paths in scope.halves.items():
        halves.setdefault(_repo(repo), []).extend(_path(p) for p in paths if p.strip())
    if not any(halves.values()):
        return Route(1, "no-scope", "no declared file scope")
    empty = sorted(repo for repo, paths in halves.items() if not paths)
    if empty:
        return Route(1, "empty-half", f"{empty[0]} is named with no files")
    threat = _threat(scope.threat_model)
    routes = [_gate_half(repo, paths, scope, threat) for repo, paths in sorted(halves.items())]
    # On a tie, report the gate that fired over the fall-through default.
    return min(routes, key=lambda r: (r.path, r.gate_id == "default"))
