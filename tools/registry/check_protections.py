#!/usr/bin/env python3
"""Refuse a weakened protection that has no recorded approval (harmonic-forge#2205).

Compares the piece manifests with the base commit. A piece whose level is `protection`
at the base may be lowered, marked `lane_only`, moved from core to the operator side or
retired only with a new `approval = "<repo>#<issue> comment <id>"` on its entry. The
comment is on that issue, by the repo's own account, unedited, and its first line is
`## Protection approval — <piece>: <change>`. A protection is never just deleted: it
moves to [[retired]].

    check_protections.py            also reads each new approval comment from GitHub
    check_protections.py --offline  reads no comment; `check` and `local-check` do

It catches a mistake, not a forgery: every lane posts as the same account, so a comment
shows what was approved and not who decided it. It does not see:
- a protection weakened another way: a wiring row removed, `needs` or `allows_on_crash`
  added, `file` pointed at another script, a permission rule or the hook's code edited;
- a protection moved from core to a module's manifest;
- a later step down of a piece that is no longer a protection;
- an old approval used again after the level was raised and the field dropped;
- with a base that spans two approved steps, which step an approval was for: it can
  refuse then, and a fetch fixes it;
- in CI and the TE runner, which read no comment, a false reference.

Exit codes: 0 nothing weakened or all of it approved; 1 refused, or nothing to compare with.
"""
from __future__ import annotations

import argparse
import fnmatch
import json
import re
import subprocess
import sys
import tomllib
from pathlib import Path
from typing import Callable, NamedTuple

FORGE_ROOT = Path(__file__).resolve().parents[2]
for _folder in ("rules", "gh", "onboard", "hooks"):
    sys.path.insert(0, str(FORGE_ROOT / "tools" / _folder))
import check_file_size as size
import hook_identity
import manifest_scope
from _carry_forward import unedited
from _lane3_env import FORGE_REPO

FOLDER = "tools/registry"
MANIFEST = "pieces.*.toml"
REMOVED = "removed"
GH_SECONDS = 30
_REFERENCE = re.compile(r"(\S+)#([0-9]+) comment ([0-9]+)")


class Unreadable(Exception):
    """A manifest in the working tree that is missing or cannot be read."""


class Weakened(NamedTuple):
    name: str
    change: str
    reference: object  # the entry's `approval` when it is new, else None


def at_base(root: Path, base: str) -> dict[str, dict]:
    """Every piece manifest in the base commit, by file name."""
    listed = size.output(root, "ls-tree", "-z", "--name-only", base, f"{FOLDER}/").decode().split("\0")
    found = {}
    for path in listed:
        name = path.rpartition("/")[2]
        if fnmatch.fnmatchcase(name, MANIFEST):
            try:
                found[name] = tomllib.loads(size.output(root, "show", f"{base}:{path}").decode())
            except ValueError as exc:
                raise size.NoBase(f"{path} at {base[:12]} is not TOML: {exc}") from exc
    if not found:
        raise size.NoBase(f"{base[:12]} holds no piece manifest")
    return found


def in_tree(root: Path, expected: dict[str, dict]) -> dict[str, dict]:
    """Every piece manifest in the working tree; each one the base has must be there."""
    paths = {path.name: path for path in (root / FOLDER).glob(MANIFEST)}
    missing = sorted(set(expected) - set(paths))
    if missing:
        raise Unreadable(f"{FOLDER}/{missing[0]} is missing")
    found = {}
    for name, path in paths.items():
        try:
            found[name] = tomllib.loads(path.read_text(encoding="utf-8"))
        except (OSError, ValueError) as exc:
            raise Unreadable(f"{FOLDER}/{name} cannot be read: {exc}") from exc
    return found


def entries(manifests: dict[str, dict], key: str) -> dict[str, tuple[object, dict]]:
    """name -> (the side of its manifest, its entry), for one array of tables."""
    return {entry.get("name"): (data.get("side"), entry)
            for data in manifests.values() for entry in data.get(key, [])}


def weakened(before: dict[str, dict], after: dict[str, dict]) -> list[Weakened]:
    """Each protection at the base that is less of one now."""
    now, retired = entries(after, "piece"), entries(after, "retired")
    found = []
    for name, (old_side, old) in entries(before, "piece").items():
        if old.get("level") != "protection":
            continue
        side, entry = now.get(name) or retired.get(name) or (None, {})
        if name in now:
            changes = [str(entry.get("level"))] if entry.get("level") != "protection" else []
            if "lane_only" in entry and "lane_only" not in old:
                changes.append("lane-only")
            if old_side == "core" and side == "operator":
                changes.append("operator-only")
        else:
            changes = ["retired" if name in retired else REMOVED]
        if changes:
            reference = entry.get("approval")
            # An unchanged reference approved an earlier change.
            new = reference if reference != old.get("approval") else None
            found.append(Weakened(name, ", ".join(changes), new))
    return found


def heading(item: Weakened) -> str:
    return f"## Protection approval — {item.name}: {item.change}"


def unresolved(item: Weakened, read: Callable[[str], dict | None] | None) -> str | None:
    """Why the change is not approved, or None when it is. With no `read`, the
    comment itself is not checked."""
    if item.reference is None:
        return "no new `approval` reference"
    parts = _REFERENCE.fullmatch(item.reference) if isinstance(item.reference, str) else None
    if parts is None:
        return "its `approval` is not `<repo>#<issue> comment <id>`"
    repo, issue, comment = parts.groups()
    if repo not in (FORGE_REPO, FORGE_REPO.partition("/")[2]):
        return f"`{item.reference}` is not in {FORGE_REPO}"
    if read is None:
        return None
    got = read(comment)
    if got is None:
        return f"`{item.reference}` cannot be read"
    if not str(got.get("issue_url")).endswith(f"/repos/{FORGE_REPO}/issues/{issue}"):
        return f"`{item.reference}` is not on that issue"
    project = manifest_scope.home_project(FORGE_REPO)
    author = (got.get("user") or {}).get("login")
    if project is None or not manifest_scope.same_login(author, project.account) or not unedited(got):
        return f"`{item.reference}` is not an unedited comment by the repo's own account"
    first = str(got.get("body")).replace("\r\n", "\n").partition("\n")[0]
    return None if first == heading(item) else f"`{item.reference}` does not start with the line for this change"


def read_comment(comment: str) -> dict | None:
    """One comment on this repo, or None when it cannot be read."""
    try:
        done = subprocess.run(["gh", "api", f"repos/{FORGE_REPO}/issues/comments/{comment}"],
                              capture_output=True, text=True, timeout=GH_SECONDS,
                              env=hook_identity.slot_env(FORGE_REPO), check=False)
        got = json.loads(done.stdout) if done.returncode == 0 else None
    except (OSError, ValueError, subprocess.SubprocessError):
        return None
    return got if isinstance(got, dict) else None


def report(items: list[Weakened], read: Callable[[str], dict | None] | None) -> list[str]:
    """One refusal for each change that is not approved."""
    lines = []
    for item in items:
        if item.change == REMOVED:
            lines.append(f"{item.name}: removed: move its entry to [[retired]] with an `approval`; "
                         "a deleted entry can hold no reference")
            continue
        why = unresolved(item, read)
        if why:
            lines.append(f"{item.name}: {item.change}: {why}\n"
                         f"  The comment's first line is exactly: {heading(item)}\n"
                         "  Lane 1 posts it with `lane-comment`, quoting the operator's words, only after "
                         "the operator has approved this change.")
    return lines


def main(argv: list[str] | None = None, root: Path = FORGE_ROOT) -> int:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("--offline", action="store_true", help="Read no approval comment from GitHub.")
    args = parser.parse_args(argv)
    try:
        # With no `origin/main`, base_commit() would compare with the last commit alone.
        size.output(root, "rev-parse", "--verify", "refs/remotes/origin/main")
        before = at_base(root, size.base_commit(root))
        items = weakened(before, in_tree(root, before))
    except size.NoBase as exc:
        print(f"check_protections: the base could not be read: {exc}", file=sys.stderr)
        return 1
    except Unreadable as exc:
        print(f"check_protections: {exc}", file=sys.stderr)
        return 1
    refused = report(items, None if args.offline else read_comment)
    if refused:
        print("\n".join(f"check_protections: {line}" for line in refused), file=sys.stderr)
        return 1
    if items and args.offline:
        print("check_protections: the approval comment was not read here; `check` and `local-check` read it")
    print(f"check_protections: {len(items)} protection(s) weakened, each with an approval"
          if items else "check_protections: no protection weakened")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
