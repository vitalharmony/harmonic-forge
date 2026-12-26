"""Which repos a grant may name: the home-repo rule (harmonic-forge#1596).

A **home repo** is registered in `projects.toml` and its owner equals its
declared `account` (ASCII lowercase). BATCH, IMC, FORCE, UI and the IMC
retirement on close scope by it instead of an operator-org literal. On the live
manifest it gives today's partition: H/F/I/O home; K/Y/D and P not.

**R1 (harmonic-forge#1527).** A grant writer reads `projects.toml` alone. This
module imports `manifest` and `manifest_protocol` only and must never import
the per-checkout overlay resolver or any path-keyed project lookup: an app
repo's own `.claude/forge.toml` can never make itself home.

**Fail closed.** Any manifest error, and a malformed repo name, is "not home":
an unreadable manifest grants nothing. `manifest_error` lets a caller for whom
"home" adds a requirement (l1_post's UI check) refuse instead of skipping it.
"""
from __future__ import annotations

from functools import lru_cache
from pathlib import Path

import manifest as _manifest
from manifest_git import _git_lines
from manifest_protocol import ManifestError, normalize_repo, origin_repo


def home_project(repo: str, manifest: Path | None = None) -> _manifest.Project | None:
    """The `projects.toml` entry for `repo` when it is a home repo, else None."""
    try:
        key = normalize_repo(repo)
        project = _manifest.by_repo(manifest).get(key)
    except Exception:  # noqa: BLE001 -- a file that is not UTF-8 raises UnicodeDecodeError
        return None
    if project is None or not project.account:
        return None
    return project if same_login(key.split("/")[0], project.account) else None


def same_login(a: object, b: object) -> bool:
    """GitHub logins compare case-insensitively: ASCII lower on both sides, never
    casefold ("ſ".casefold() is "s", pitch revision 4). A non-string is no login."""
    return (isinstance(a, str) and isinstance(b, str) and a.isascii() and b.isascii()
            and a.lower() == b.lower())


def manifest_error(manifest: Path | None = None) -> str | None:
    """Why `projects.toml` cannot be loaded, or None when it loads."""
    try:
        _manifest.load(manifest)
    except Exception as exc:  # noqa: BLE001 -- the same errors `home_project` reads as "not home"
        return f"{type(exc).__name__}: {exc}"
    return None


@lru_cache(maxsize=None)
def _projects_once(manifest: Path) -> dict[str, _manifest.Project]:
    """`by_repo`, read once per process; empty when it cannot be read. A hook asks
    once per command segment, and a long command must not outrun its time limit."""
    try:
        return _manifest.by_repo(manifest)
    except (ManifestError, OSError):
        return {}


def raw_post_guarded(repo: str | None, manifest: Path | None = None) -> bool:
    """Whether Lane 1's raw `post-comment` is refused for `repo` (harmonic-forge#1597):
    False only for a registered repo whose protocol table leaves
    `lane1_raw_post_comment` false. An unnamed, malformed or unregistered repo,
    one with no protocol table, and an unreadable manifest are all guarded."""
    if repo is None:
        return True
    try:
        project = _projects_once(manifest or _manifest.manifest_path()).get(normalize_repo(repo))
    except ManifestError:
        return True
    return project is None or project.protocol is None or project.protocol.lane1_raw_post_comment


@lru_cache(maxsize=None)
def branch_hints(manifest: Path | None = None) -> dict[str, _manifest.Project] | None:
    """`{name and prefix, lowercase: project}` for each home repo whose board its own
    account owns (harmonic-forge#1598); None when the manifest cannot be read or used.

    None is not the empty dict: the Tier gate skips a branch it cannot name, so an
    unreadable manifest must be told apart from one that has no such repo. Every field
    a hint is used for is read here, so a wrong type fails here and not in the gate."""
    try:
        hints: dict[str, _manifest.Project] = {}
        for repo, project in _manifest.by_repo(manifest).items():
            for value in (project.board_owner, project.board_number, project.path):
                if value is not None and not isinstance(value, str):
                    raise ManifestError(f"{repo}: board_owner, board_number and path must be text")
            if not (project.board and same_login(repo.split("/")[0], project.account)
                    and same_login(project.board_owner, project.account)):
                continue
            _ = project.checkout
            hints.update({project.name.lower(): project, project.prefix.lower(): project})
        return hints
    except Exception:  # noqa: BLE001 -- whatever the error, the answer is "unreadable"
        return None


def worktree_target(folder: str, manifest: Path | None = None) -> str | None:
    """The branch hint of the project whose checkout folder is named `folder`, in any
    letter case, else None. By name only: a lookup by path would need a root, and a
    root that does not match skips the Tier gate (harmonic-forge#1529)."""
    for project in (branch_hints(manifest) or {}).values():
        if project.checkout and project.checkout.name.lower() == folder.lower():
            return project.name.lower()
    return None


@lru_cache(maxsize=None)
def forge_project() -> _manifest.Project | None:
    """The registered project this forge checkout is, by its own `origin`; None when it
    has none, or is not registered. It holds in any checkout, worktree and CI runner."""
    try:
        root = Path(__file__).resolve().parents[2]
        origin = _git_lines("-C", str(root), "remote", "get-url", "origin", timeout=2)
        return _manifest.by_repo().get(origin_repo(origin[0]))
    except Exception:  # noqa: BLE001 -- "cannot tell" is None, and each caller states what that means
        return None
