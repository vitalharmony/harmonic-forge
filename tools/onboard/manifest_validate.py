"""Cross-entry validation for :mod:`manifest` (harmonic-forge#1527).

Moved verbatim from `manifest.py` to keep that file under R-0006's 300-line
cap, with the `min_version` helpers both `manifest.load()` and
the per-checkout overlay resolver (harmonic-forge#1527) validate through. `Project` is typed
under `TYPE_CHECKING` only, so this module never imports `manifest` at runtime
(no cycle).
"""
from __future__ import annotations

import re
from pathlib import Path
from typing import TYPE_CHECKING

from manifest_protocol import ManifestError

if TYPE_CHECKING:
    from manifest import Project

#: A version-shaped milestone title, the shape of
#: tools/gh/release_milestone.RELEASE_TITLE (tools/onboard does not import tools/gh).
_VERSION_TITLE = re.compile(r"^\d+(?:\.\d+)*$")

#: Forge's own release tags, SemVer (docs/ROADMAP.md). `[0-9]`: `\d` matches non-ASCII digits.
_VERSION = re.compile(r"v(0|[1-9][0-9]*)\.(0|[1-9][0-9]*)\.(0|[1-9][0-9]*)")
#: GitHub login grammar, ASCII only (harmonic-forge#1596).
_LOGIN = re.compile(r"[A-Za-z0-9][A-Za-z0-9-]{0,38}")
#: One lowercase path segment, the status-hub page (harmonic-forge#1878).
_BOARD_PATH = re.compile(r"/[a-z0-9]+(?:-[a-z0-9]+)*")
#: A tuple, so an unhashable value is refused, not raised as TypeError.
_AUDIENCES = ("operator-only", "client")


def check_min_version(value: object, label: str, name: str) -> None:
    """`min_version` is absent or a forge release tag, `vX.Y.Z`."""
    if value is None:
        return
    if not isinstance(value, str) or not _VERSION.fullmatch(value):
        raise ManifestError(f"{label}: {name} min_version {value!r} is not vX.Y.Z")


def parse_version(value: str) -> tuple[int, int, int]:
    """`(major, minor, patch)` of a valid `vX.Y.Z`, for `doctor`."""
    match = _VERSION.fullmatch(value)
    if match is None:
        raise ManifestError(f"version {value!r} is not vX.Y.Z")
    return int(match.group(1)), int(match.group(2)), int(match.group(3))


def check_status_board(project: Project, seen: dict[str, str], target: Path | str) -> None:
    """`board_path` and `audience` (harmonic-forge#1878). `seen` maps path to project."""
    where = f"{target}: {project.name}"
    if project.audience is not None and project.audience not in _AUDIENCES:
        raise ManifestError(
            f"{where} audience {project.audience!r} is not one of {', '.join(_AUDIENCES)}")
    path = project.board_path
    if path is None:
        return
    if not isinstance(path, str) or not _BOARD_PATH.fullmatch(path):
        raise ManifestError(
            f"{where} board_path {path!r} is not one lowercase path segment, such as /alpha")
    if project.audience is None:
        raise ManifestError(f"{where} sets board_path but declares no audience")
    if path in seen:
        raise ManifestError(
            f"{target}: board_path {path!r} claimed by both {seen[path]} and {project.name}")
    seen[path] = project.name


def validate(projects: list[Project], target: Path | str) -> None:
    seen_prefix: dict[str, str] = {}
    seen_repo: dict[str, str] = {}
    seen_board: dict[str, str] = {}
    for project in projects:
        check_status_board(project, seen_board, target)
        if not isinstance(project.onboarded, bool):
            raise ManifestError(
                f"{target}: {project.name} onboarded must be boolean")
        # harmonic-forge#1596: one ASCII letter (`ı` is alpha), unique in any case.
        # Never L (harmonic-forge#1535, rules/lane-shorthand.md).
        if not isinstance(project.prefix, str) or not re.fullmatch(r"[A-KM-Za-km-z]", project.prefix):
            raise ManifestError(
                f"{target}: {project.name} prefix {project.prefix!r} must be a "
                "single letter, ASCII A-Z, and never L: L2 means Lane 2")
        clash = seen_prefix.get(project.prefix.upper())
        if clash:
            raise ManifestError(
                f"{target}: prefix {project.prefix!r} claimed by both {clash} "
                f"and {project.name}")
        seen_prefix[project.prefix.upper()] = project.name
        if project.repo:
            if project.repo.count("/") != 1:
                raise ManifestError(
                    f"{target}: {project.name} repo {project.repo!r} is not owner/name")
            dupe = seen_repo.get(project.repo)
            if dupe:
                raise ManifestError(
                    f"{target}: {project.repo} declared twice ({dupe}, {project.name})")
            seen_repo[project.repo] = project.name
            if not project.account:  # harmonic-forge#804: no repo without an identity
                raise ManifestError(f"{target}: {project.name} declares a repo but no `account`")
        if project.account is not None and not (  # harmonic-forge#1596: a login, or no account
                isinstance(project.account, str) and _LOGIN.fullmatch(project.account)):
            raise ManifestError(
                f"{target}: {project.name} account {project.account!r} is not a GitHub login")
        if project.active_milestones and not project.milestones:  # harmonic-forge#952
            raise ManifestError(
                f"{target}: {project.name} lists active_milestones but carries no milestones")
        # harmonic-forge#1382 C1: the release is `@current-release`, resolved
        # by the one definition R-0404 and the filing gate use; a version
        # literal here drifts from them at the first turnover.
        pinned = [m for m in project.active_milestones if _VERSION_TITLE.match(m)]
        if pinned:
            raise ManifestError(
                f"{target}: {project.name} pins release milestone(s) {pinned} in "
                "active_milestones; use \"@current-release\" (harmonic-forge#1382)")
        if project.onboarded and not project.repo:
            raise ManifestError(
                f"{target}: {project.name} is onboarded but declares no repo")
        if project.onboarded and not project.workspace:  # harmonic-forge#917
            raise ManifestError(f"{target}: {project.name} is onboarded but declares no workspace")
        if project.onboarded and project.protocol is None:
            raise ManifestError(
                f"{target}: {project.name} is onboarded but declares no [project.protocol]")
