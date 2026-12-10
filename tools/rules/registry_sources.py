#!/usr/bin/env python3
"""Where the rule-registry federation lives, derived from `projects.toml`
(harmonic-forge#1572).

`check_cross_registry.py` and `check_absolutes.py` compare forge's registry
with every sibling registry, and `query_rules.py --hooks-report` reads every
federation checkout's hook wiring. All three used to name the operator's own
checkout paths. This module derives both lists from `manifest.load()`, so an
adopter's registry is found wherever their `projects.toml` puts it.

**The rule.** A project is in the federation when it is onboarded and its main
checkout holds a registry: `.claude/rules/registry.toml` (a consuming
project's) or `tools/rules/registry.toml` (forge's own). A sibling registry is
the first `.claude/rules/registry.toml` that exists over the project's
`[checkout, *worktrees]`, one per project, so its lane copies never count twice.
Order is manifest order.

**`projects.toml` only.** `manifest.load()` never reaches an app repo's
`.claude/forge.toml`, and this module imports only `manifest`: the overlay has
its named consumers and this is not one of them (harmonic-forge#1527 R1, whose
structural grep must never list this file). The overlay also cannot set `path`
or `worktree_dir`, so it could never carry a registry location.

No account, org, project name or projects root is written here; every path
comes from the manifest. A malformed manifest raises `ManifestError`, and each
caller decides how loudly to fail.
"""
from __future__ import annotations

import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "onboard"))
import manifest  # noqa: E402
from manifest import ManifestError, Project  # noqa: E402,F401 -- re-exported for callers

REGISTRY_RELPATH = Path(".claude") / "rules" / "registry.toml"
FORGE_REGISTRY_RELPATH = Path("tools") / "rules" / "registry.toml"
SETTINGS_RELPATH = Path(".claude") / "settings.json"


def _roots(project: Project) -> list[Path]:
    """The project's main checkout, then its lane worktrees."""
    return [project.checkout, *project.worktrees] if project.checkout else []


def _onboarded(manifest_file: Path | None) -> list[Project]:
    return [p for p in manifest.load(manifest_file) if p.onboarded and p.checkout]


def sibling_registries(manifest_file: Path | None = None) -> list[Path]:
    """One `.claude/rules/registry.toml` per onboarded project that has one:
    the first existing over `[checkout, *worktrees]`, in manifest order."""
    found: list[Path] = []
    for project in _onboarded(manifest_file):
        for root in _roots(project):
            candidate = root / REGISTRY_RELPATH
            if candidate.is_file():
                found.append(candidate)
                break
    return found


def federation(manifest_file: Path | None = None) -> list[Project]:
    """Onboarded projects whose main checkout holds a rule registry."""
    return [p for p in _onboarded(manifest_file)
            if (p.checkout / REGISTRY_RELPATH).is_file()
            or (p.checkout / FORGE_REGISTRY_RELPATH).is_file()]


def wiring_locations(manifest_file: Path | None = None) -> dict[str, Path]:
    """`{resolved root: root/.claude/settings.json}` for every checkout and lane
    worktree of every federation project. Keyed by the resolved path, never the
    directory name, so two checkouts sharing a name both appear."""
    out: dict[str, Path] = {}
    for project in federation(manifest_file):
        for root in _roots(project):
            resolved = root.resolve()
            out[str(resolved)] = resolved / SETTINGS_RELPATH
    return out
