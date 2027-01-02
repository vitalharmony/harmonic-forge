#!/usr/bin/env python3
"""Write forge's hooks and permission rules into each registered repo's untracked
settings (harmonic-forge#2218 and harmonic-forge#2206, pieces 3a and 5a of harmonic-forge#2202).

    sync_pieces.py --all             every repo in projects.toml that has a checkout
    sync_pieces.py --project <dir>   the registered repo that this folder belongs to

A plain `claude` session gets only the hooks its own repo names. This writes every hook
and permission rule of the piece manifests that is not lane-only, with the text the lanes
use, into `.claude/settings.local.json` of each repo's main checkout and lane worktrees, and
of no other worktree, one that `--project` names included. A hook whose text is the same in two settings files runs once, so a repo that already names
one is not a special case. Left out: the operator pieces that `lane_hook_overlay` turns
off, a piece whose `needs` the checkout does not meet, and an optional piece that the
repo's `[project.opt_out]` names with a reason. Any other opt-out is reported and its
piece stays.

A permission rule is never removed. A hook line that forge wrote and no longer wants is, and
so is any line for a script that the forge root does not have, which can only refuse calls.
One exception: a hook moved to the user settings, an agent or Codex keeps its old line, which
looks like one that a person added, until someone removes it by hand.

It runs only from the registered forge root, on `main` or a tag: from a feature
worktree it would push unmerged pieces everywhere. It validates every manifest
before it opens a repo, and it never writes a file that git tracks or does not ignore.
It rewrites a settings file whole, so one that Python cannot write back as it was, a
repeated key for example, is skipped and named.

Exit: 0 done; 1 a file was skipped for an error, an opt-out was refused, the lock was held,
or a bad `worktree_dir` leaves it unknown whose folder `--project` is; 2 a manifest is invalid, `lane_hook_overlay` is not declared, or git cannot say where
the forge root or the main checkout of `--project` is; 3 this checkout may not sync;
4 `--project` names a folder of no registered repo.

Size analysis: it has one responsibility, to bring a repo's settings file to what the
manifests say. It is better kept together because what is written, which lines count as
forge's own and how the two are merged must agree, and one change usually touches all three.
"""
from __future__ import annotations

import argparse
import contextlib
import copy
import fcntl
import json
import os
import re
import stat
import sys
import time
from collections.abc import Callable, Iterator
from dataclasses import dataclass
from pathlib import Path

FORGE_ROOT = Path(__file__).resolve().parents[2]
for _folder in ("onboard", "registry", "lane", "settings"):
    sys.path.insert(0, str(FORGE_ROOT / "tools" / _folder))

import generate_lists
import hookset_root
import instance
import manifest
import pieces
from manifest_git import _git_lines, checkout_root, main_checkout

#: The one `fact:` need this can answer: the repo runs its own Lane 3.
LANE_3 = "fact:lane-3"
SETTINGS = ".claude/settings.local.json"
TEMP_NAME = "forge-sync-settings.tmp"
LOCK_WAIT_S = 5.0
MERGE_TRIES = 3


class Skip(Exception):
    """This file is left as it is; the message says why."""


class Invalid(Exception):
    """A manifest cannot be used, or git cannot answer: nothing is written anywhere."""


def may_sync() -> str | None:
    """Why this checkout may not sync, or None when it may."""
    if FORGE_ROOT not in [p.checkout for p in manifest.load()]:
        return f"{FORGE_ROOT} is not the forge root that projects.toml registers"
    # Both succeed with another answer when it is not so, and fail only when git does.
    branch = _git_lines("-C", str(FORGE_ROOT), "rev-parse", "--symbolic-full-name", "HEAD")
    tags = _git_lines("-C", str(FORGE_ROOT), "tag", "--points-at", "HEAD")
    if branch is None or tags is None:
        raise Invalid(f"git cannot say which branch or tag {FORGE_ROOT} is at")
    if branch != ["refs/heads/main"] and not tags:
        return f"{FORGE_ROOT} is not on main or at a tag"
    return None


@dataclass(frozen=True)
class Wanted:
    """What one checkout's file must hold."""
    hooks: dict[str, list[dict]]  # event -> forge's blocks
    rules: dict[str, list[str]]   # `ask` and `deny` -> the permission rules


class Source:
    """What the manifests, read once, hold for plain sessions on this machine."""

    def __init__(self, projects: list[manifest.Project]) -> None:
        """Everything that can be wrong with a manifest is found here, before any write."""
        try:
            manifests = {path.name: pieces.load(path) for path in pieces.MANIFESTS}
            if found := pieces.problems(manifests):
                raise Invalid("\n".join(found))
            overlay = instance.lane_hook_overlay()[0]
        except ValueError as exc:  # a ManifestError is one
            raise Invalid(str(exc)) from exc
        every = [p for data in manifests.values() for p in data["piece"]]
        self._levels = {p["name"]: p["level"] for p in every}
        #: side -> its pieces that this machine's plain sessions can get
        self._pieces = {data["side"]: [
            p for p in data["piece"] if p["kind"] in ("hook", "permission") and "lane_only" not in p
            and (data["side"] == "core" or overlay in ("operator", "learning" if p.get("learning") else "belt"))]
            for data in manifests.values()}
        for piece in (p for held in self._pieces.values() for p in held):
            if unknown := [n for n in piece.get("needs", []) if not n.startswith("file:") and n != LANE_3]:
                raise Invalid(f"{piece['name']}: the sync cannot tell whether a repo has {', '.join(unknown)}")
        self._built: dict[frozenset[str], Wanted] = {}
        try:
            self._build(frozenset(self._levels))
        except (generate_lists.Refused, hookset_root.SetError, OSError) as exc:
            raise Invalid(str(exc)) from exc
        #: the scripts whose lines the sync writes, then also those of the retired hooks
        self._files = {p["file"] for p in every if p["kind"] == "hook"
                       and any(w.get("list", "lane") in ("lane", "repo") for w in p.get("wiring", []))}
        #: what some machine's sync writes, so what an opt-out can leave out
        self._synced = {p["name"] for p in every if "lane_only" not in p
                        and (p["kind"] == "permission" or p["kind"] == "hook" and p["file"] in self._files)}
        self._files |= {e["file"] for data in manifests.values() for e in data.get("retired", []) if "file" in e}
        self._own = []
        for form in (hookset_root.PLAIN_COMMAND, hookset_root.GUARDED_COMMAND):
            before, after = map(re.escape, form.split(f"{hookset_root.PLACEHOLDER}/{{script}}"))
            self._own.append(re.compile(f'{before}(?P<root>[^"]+)/(?P<file>tools/[\\w/-]+\\.py){after}'))
        self._elsewhere = []  # the registered checkouts that are not forge's
        for project in projects:
            if project.checkout and project.checkout != FORGE_ROOT:
                self._elsewhere.append(project.checkout)
                with contextlib.suppress(Exception):  # `sync` names a bad `worktree_dir`
                    self._elsewhere += project.worktrees

    def _build(self, names: frozenset[str]) -> Wanted:
        """The hooks and rules of the pieces in `names`, as the generated lists hold them."""
        if names not in self._built:
            hooks: dict[str, list[dict]] = {}
            rules: dict[str, list[str]] = {"ask": [], "deny": []}
            for side, held in self._pieces.items():
                made = generate_lists.no_lane_list(side, {"piece": [p for p in held if p["name"] in names]})
                for event, blocks in hookset_root.render_checked(made, FORGE_ROOT)["hooks"].items():
                    hooks.setdefault(event, []).extend(blocks)
                for field, listed in made.get("permissions", {}).items():
                    rules[field] += listed
            self._built[names] = Wanted(hooks, rules)
        return self._built[names]

    def opt_outs(self, project: manifest.Project) -> tuple[set[str], list[str]]:
        """(the pieces `project` may leave out, a line for each opt-out that is not one)."""
        good, bad = set(), []
        for name, reason in project.opt_out:
            level = self._levels.get(name, "retired or unknown")
            if level != "optional":
                bad.append(f"{project.name}: opt-out of {name!r} ignored: it is {level}, and only "
                           "an optional piece can be left out")
            elif name not in self._synced:
                bad.append(f"{project.name}: opt-out of {name!r} ignored: this sync does not write it")
            elif not isinstance(reason, str) or not reason.strip():
                bad.append(f"{project.name}: opt-out of {name!r} ignored: it gives no reason")
            else:
                good.add(name)
        return good, bad

    def wanted(self, project: manifest.Project, checkout: Path) -> Wanted:
        """What `checkout`, one of `project`'s, must hold."""
        def met(need: str) -> bool:
            if need == LANE_3:
                return bool(project.protocol and project.protocol.runs_lane3)
            return (checkout / need.removeprefix("file:")).exists()
        left_out = self.opt_outs(project)[0]
        return self._build(frozenset(
            p["name"] for held in self._pieces.values() for p in held
            if p["name"] not in left_out and all(map(met, p.get("needs", [])))))

    def owns(self, command: str) -> bool:
        """Whether this line is forge's to remove: a declared or retired hook, under a root that
        forge writes (`${HOME}/` or absolute) and that is not in another registered repo, which
        may have a script of the same name. Under this forge root, so is a script that is gone."""
        found = next((m for own in self._own if (m := own.fullmatch(command))), None)
        if found is None:
            return False
        root = Path(re.sub(r"^\$(?:HOME|\{HOME\})(?=/)", lambda _: str(hookset_root.shell_home()), found["root"]))
        declared = found["file"] in self._files
        if root.is_absolute() and root.resolve() == FORGE_ROOT:
            return declared or not (FORGE_ROOT / found["file"]).exists()
        return declared and root.is_absolute() and not any(
            root.resolve().is_relative_to(c) for c in self._elsewhere)


def merged(settings: dict, wanted: Wanted, owns: Callable[[str], bool]) -> dict:
    """`settings` with forge's own handlers replaced by `wanted.hooks`, and each rule of
    `wanted.rules` it lacks added; all else as it was. It never removes a rule."""
    out = copy.deepcopy(settings)
    hooks = out.setdefault("hooks", {})
    if not isinstance(hooks, dict):
        raise Skip("`hooks` is not an object")
    for event, listed in list(hooks.items()):
        if not isinstance(listed, list):
            raise Skip(f"`hooks.{event}` is not a list")
        kept = []
        for block in listed:
            handlers = block.get("hooks") if isinstance(block, dict) else None
            if isinstance(handlers, list):
                others = [h for h in handlers if not (
                    isinstance(h, dict) and isinstance(h.get("command"), str) and owns(h["command"]))]
                if handlers and not others:
                    continue
                block["hooks"] = others
            kept.append(block)
        if listed and not kept:
            del hooks[event]
        else:
            hooks[event] = kept
    for event, new in wanted.hooks.items():
        hooks.setdefault(event, []).extend(copy.deepcopy(new))
    held = out.get("permissions", {})
    if not isinstance(held, dict):
        raise Skip("`permissions` is not an object")
    for field, rules in wanted.rules.items():
        listed = held.get(field, [])
        if not isinstance(listed, list):
            raise Skip(f"`permissions.{field}` is not a list")
        if missing := [rule for rule in rules if rule not in listed]:
            out.setdefault("permissions", {})[field] = [*listed, *missing]
    return out


def _read(path: Path) -> tuple[bytes, int] | None:
    """The file's bytes and mode, or None when it is absent. Never through a link."""
    try:
        mode = path.lstat().st_mode
    except FileNotFoundError:
        return None
    if not stat.S_ISREG(mode):
        raise Skip("it is not a regular file")
    return path.read_bytes(), stat.S_IMODE(mode)


def _write_temp(temp: Path, data: bytes, mode: int) -> None:
    temp.unlink(missing_ok=True)  # a killed run may have left one
    with open(temp, "xb") as handle:
        handle.write(data)
    temp.chmod(mode)


def _git_dir(checkout: Path) -> Path:
    """`checkout`'s own git folder, once git confirms the file is safe to write."""
    folder = checkout / ".claude"
    if os.path.lexists(folder) and (folder.is_symlink() or not folder.is_dir()):
        raise Skip("`.claude` is not a real folder")
    # Asked from `.claude`, so that a repo of its own in there answers for itself.
    top = _git_lines("-C", str(folder if folder.exists() else checkout),
                     "rev-parse", "--show-toplevel", "--absolute-git-dir")
    if top is None or len(top) != 2 or Path(top[0]).resolve() != checkout.resolve():
        raise Skip("the file is not in a git checkout of this folder, or git failed")
    if _git_lines("-C", str(checkout), "ls-files", "--", SETTINGS) != []:
        raise Skip("git tracks it, or git failed")
    if _git_lines("-C", str(checkout), "check-ignore", "-q", "--", SETTINGS) is None:
        raise Skip("git does not ignore it, or git failed")
    return Path(top[1])


def sync_checkout(checkout: Path, wanted: Wanted, owns: Callable[[str], bool]) -> str:
    """Bring one checkout's file up to date: "written" or "unchanged", else raises Skip."""
    temp = _git_dir(checkout) / TEMP_NAME
    path = checkout / SETTINGS
    before = _read(path)
    for _ in range(MERGE_TRIES):
        try:
            settings = json.loads(before[0]) if before else {}
        except (ValueError, RecursionError) as exc:
            raise Skip(f"cannot read it as JSON: {exc}") from exc
        if not isinstance(settings, dict):
            raise Skip("it is not a JSON object")
        result = merged(settings, wanted, owns)
        if result == settings:
            return "unchanged"
        same = json.dumps(settings, indent=2, ensure_ascii=False).encode("utf-8")
        if before and b"".join(before[0].split()) != b"".join(same.split()):
            raise Skip("Python cannot write it back as it is (a repeated key, or an escaped character)")
        data = (json.dumps(result, indent=2, ensure_ascii=False) + "\n").encode("utf-8")
        try:
            _write_temp(temp, data, before[1] if before else 0o644)
            path.parent.mkdir(exist_ok=True)
            now = _read(path)  # a session may have saved a permission since
            if now == before:
                os.replace(temp, path)
                return "written"
            before = now
        finally:
            temp.unlink(missing_ok=True)
    raise Skip(f"it changed {MERGE_TRIES} times during the sync")


@contextlib.contextmanager
def _lock() -> Iterator[bool]:
    """One sync at a time; False when another still holds the lock after the wait."""
    state = Path.home() / ".claude" / "state"
    state.mkdir(parents=True, exist_ok=True)
    deadline = time.monotonic() + LOCK_WAIT_S
    with open(state / "forge-sync.lock", "a", encoding="utf-8") as handle:
        while True:
            try:
                fcntl.flock(handle, fcntl.LOCK_EX | fcntl.LOCK_NB)
                break
            except BlockingIOError:
                if time.monotonic() >= deadline:
                    yield False
                    return
                time.sleep(0.05)
        yield True


def sync(projects: list[manifest.Project], source: Source) -> int:
    """Every checkout of `projects`; one failure never stops the rest. The exit code."""
    code = 0
    for project in projects:
        for line in source.opt_outs(project)[1]:  # first: a misplaced table can swallow `path`
            code = 1
            print(f"sync_pieces: {line}", file=sys.stderr)
        if project.checkout is None:
            continue
        try:
            checkouts = [project.checkout, *project.worktrees]
        except Exception as exc:  # a `worktree_dir` that names no folder
            code = 1
            print(f"sync_pieces: {project.name}: skipped, {exc}", file=sys.stderr)
            continue
        for checkout in checkouts:
            try:
                try:
                    checkout.stat()  # `exists()` can hide a folder that cannot be entered
                except (FileNotFoundError, NotADirectoryError):
                    if checkout == project.checkout:
                        print(f"sync_pieces: {project.name}: no checkout on this machine")
                        break
                    continue
                done = sync_checkout(checkout, source.wanted(project, checkout), source.owns)
                print(f"sync_pieces: {checkout / SETTINGS}: {done}", flush=True)  # a time limit loses none
            except Exception as exc:  # whatever it is, the next checkout still runs
                code = 1
                print(f"sync_pieces: {checkout / SETTINGS}: skipped, {exc}", file=sys.stderr)
    return code


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    which = parser.add_mutually_exclusive_group(required=True)
    which.add_argument("--all", action="store_true", help="every registered repo with a checkout")
    which.add_argument("--project", type=Path, help="any folder of one registered repo")
    args = parser.parse_args(argv)
    try:
        with _lock() as held:
            if not held:
                print("sync_pieces: nothing written: another sync is running", file=sys.stderr)
                return 1
            # Asked and read under the lock, so a sync that waited acts on what is current.
            if reason := may_sync():
                print(f"sync_pieces: nothing written: {reason}", file=sys.stderr)
                return 3
            projects = manifest.load()
            source = Source(projects)
            if args.project:
                folder = args.project.expanduser().resolve()
                mine: list[manifest.Project] = []
                unread: list[str] = []
                for project in projects:  # by path first: a lane path can hold a separate clone
                    try:
                        if folder == project.checkout or folder in project.worktrees:
                            mine.append(project)
                    except Exception:  # a `worktree_dir` that names no folder
                        unread.append(project.name)
                if not mine and (root := checkout_root(folder)):
                    main_folder = main_checkout(root)
                    mine = [p for p in projects if p.checkout == main_folder]
                projects = mine
                if not projects and unread:
                    print(f"sync_pieces: nothing written: {args.project} may be a lane folder of "
                          f"{', '.join(unread)}, whose `worktree_dir` names no folder", file=sys.stderr)
                    return 1
                if not projects:
                    print(f"sync_pieces: {args.project} is in no registered repo", file=sys.stderr)
                    return 4
            return sync(projects, source)
    except (Invalid, manifest.ManifestError) as exc:
        print(f"sync_pieces: nothing written: {exc}", file=sys.stderr)
        return 2


if __name__ == "__main__":
    raise SystemExit(main())
