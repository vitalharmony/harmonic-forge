#!/usr/bin/env python3
"""Where the sibling rule registry and the hook-wiring checkouts live, derived
from `projects.toml` (harmonic-forge#1572).

`check_cross_registry.py` and `check_absolutes.py` compare forge's registry
with the one sibling registry (more than one is refused), and
`query_rules.py --hooks-report` reads every onboarded checkout's hook
wiring. All three used to name the operator's own checkout paths. This module
derives both lists from `manifest.load()`, so an adopter's registry is found
wherever their `projects.toml` puts it.

**The lists.** Both iterate the onboarded projects with a checkout, in
manifest order. `wiring_locations()` lists every root (`[checkout,
*worktrees]`) of every one, whatever registry it holds, absent ones included
so the hooks report shows them absent. `sibling_registries()` takes, per
project, the first `.claude/rules/registry.toml` over its roots, so lane
copies never count twice. Which checkouts wire hooks is not tied to which hold
a registry (harmonic-forge#1572 sticky-wicket cut B).

**`projects.toml` only.** `manifest.load()` never reaches an app repo's
`.claude/forge.toml`, and this module imports only `manifest`: the overlay has
its named consumers and this is not one of them (harmonic-forge#1527 R1, whose
structural grep must never list this file). The overlay also cannot set `path`
or `worktree_dir`, so it could never carry a registry location.

No account, org, project name or projects root is written here; every path
comes from the manifest. A malformed manifest raises `ManifestError`, and each
caller decides how loudly to fail: that includes a manifest that is not UTF-8,
a `~user` path that cannot be expanded, and an onboarded project whose `path`
or `worktree_dir` is blank or not a string.
"""
from __future__ import annotations

import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "onboard"))
import manifest  # noqa: E402
from manifest import ManifestError, Project  # noqa: E402,F401 -- re-exported for callers

REGISTRY_RELPATH = Path(".claude") / "rules" / "registry.toml"
SETTINGS_RELPATH = Path(".claude") / "settings.json"


def _roots(project: Project) -> list[Path]:
    """The project's main checkout, then its lane worktrees."""
    return [project.checkout, *project.worktrees] if project.checkout else []


def _onboarded(manifest_file: Path | None) -> list[Project]:
    """Onboarded projects with a checkout. Every manifest fault is a
    `ManifestError`, never a traceback: invalid UTF-8, a `~user` path whose
    home cannot be found and an unresolvable path are wrapped, and a `path` or
    `worktree_dir` that is blank or not a string is refused rather than read
    as "no checkout" or "beside the checkout"."""
    try:
        projects = [p for p in manifest.load(manifest_file) if p.onboarded]
        for project in projects:
            for field in ("path", "worktree_dir"):
                value = getattr(project, field)
                if value is not None and not (isinstance(value, str) and value.strip()):
                    raise ManifestError(f"{project.name} is onboarded with a blank or "
                                        f"non-string `{field}` ({value!r})")
            _roots(project)
    # UnicodeDecodeError is a ValueError; expanduser() raises RuntimeError for
    # an unknown `~user`, and resolve() can raise OSError.
    except (TypeError, ValueError, RuntimeError, OSError) as exc:
        raise ManifestError(f"cannot read the manifest: {exc}") from exc
    return [p for p in projects if p.checkout]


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


def wiring_locations(manifest_file: Path | None = None) -> dict[str, Path]:
    """`{resolved root: root/.claude/settings.json}` for every checkout and lane
    worktree of every onboarded project, present or not. Keyed by the
    resolved path, never the directory name, so two checkouts sharing a name
    both appear."""
    out: dict[str, Path] = {}
    for project in _onboarded(manifest_file):
        for root in _roots(project):
            resolved = root.resolve()
            out[str(resolved)] = resolved / SETTINGS_RELPATH
    return out
