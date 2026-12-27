#!/usr/bin/env python3
"""Write forge's hook lines into each registered repo's untracked settings
(harmonic-forge#2218, piece 3a of harmonic-forge#2202).

    sync_pieces.py --all             every repo in projects.toml that has a checkout
    sync_pieces.py --project <dir>   one registered repo

A plain `claude` session gets only the hooks its own repo names. This writes the
hooks in `SYNCED`, with the text the lanes use, into `.claude/settings.local.json`
of each repo's main checkout and lane worktrees. A hook whose text is the same in
two settings files runs once, so a repo that already names one is not a special case.

It runs only from the registered forge root, on `main` or a tag: from a feature
worktree it would push unmerged pieces everywhere. It validates every manifest
before it opens a repo, and it never writes a file that git tracks or does not ignore.
It rewrites a settings file whole, so one that Python cannot write back as it was, a
repeated key for example, is skipped and named.

Exit: 0 done; 1 a file was skipped for an error, or the lock was held; 2 a manifest
is invalid, or git cannot say where the forge root is; 3 this checkout may not sync.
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
from collections.abc import Iterator
from pathlib import Path

FORGE_ROOT = Path(__file__).resolve().parents[2]
for _folder in ("onboard", "registry", "lane"):
    sys.path.insert(0, str(FORGE_ROOT / "tools" / _folder))

import hookset_root  # noqa: E402
import manifest  # noqa: E402
import pieces  # noqa: E402
from manifest_git import _git_lines  # noqa: E402

#: The hooks this delivers. The manifest will name more before the piece that
#: delivers them ships, so they are listed here until then (harmonic-forge#2202, 5a).
SYNCED = ("expand_lane_shorthand", "role_digest")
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


def wanted() -> tuple[dict[str, list[dict]], re.Pattern[str]]:
    """(event -> the blocks to write, a pattern for any command that is forge's own)."""
    try:
        manifests = {path.name: pieces.load(path) for path in pieces.MANIFESTS}
    except pieces.ManifestError as exc:
        raise Invalid(str(exc)) from exc
    if found := pieces.problems(manifests):
        raise Invalid("\n".join(found))
    hooks = [p for m in manifests.values() for p in m["piece"]
             if p["kind"] == "hook" and p["name"] in SYNCED]
    if missing := set(SYNCED) - {p["name"] for p in hooks}:
        raise Invalid(f"no manifest declares {', '.join(sorted(missing))}")
    stored: dict[str, list[dict]] = {}
    rows = [(w["order"], p["file"], w) for p in hooks for w in p["wiring"]]
    for _order, file, wiring in sorted(rows, key=lambda row: row[0]):
        form = hookset_root.GUARDED_COMMAND if wiring["guarded"] else hookset_root.PLAIN_COMMAND
        handler = {"type": "command", "command": form.replace("{script}", file)}
        if "timeout" in wiring:
            handler["timeout"] = wiring["timeout"]
        block = {"matcher": wiring["matcher"]} if "matcher" in wiring else {}
        stored.setdefault(wiring["event"], []).append({**block, "hooks": [handler]})
    try:
        blocks = hookset_root.render_checked({"hooks": stored}, FORGE_ROOT)["hooks"]
    except (hookset_root.SetError, OSError) as exc:
        raise Invalid(str(exc)) from exc
    texts = [form.replace("{script}", p["file"]) for p in hooks
             for form in (hookset_root.PLAIN_COMMAND, hookset_root.GUARDED_COMMAND)]
    own = "|".join('[^"]+'.join(map(re.escape, text.split(hookset_root.PLACEHOLDER)))
                   for text in texts)
    return blocks, re.compile(own)


def merged(settings: dict, blocks: dict[str, list[dict]], own: re.Pattern[str]) -> dict:
    """`settings` with forge's own handlers replaced by `blocks`; all else as it was."""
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
                    isinstance(h, dict) and isinstance(h.get("command"), str)
                    and own.fullmatch(h["command"]))]
                if handlers and not others:
                    continue
                block["hooks"] = others
            kept.append(block)
        if listed and not kept:
            del hooks[event]
        else:
            hooks[event] = kept
    for event, new in blocks.items():
        hooks.setdefault(event, []).extend(copy.deepcopy(new))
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


def sync_checkout(checkout: Path, blocks: dict[str, list[dict]], own: re.Pattern[str]) -> str:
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
        result = merged(settings, blocks, own)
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


def sync(projects: list[manifest.Project], blocks: dict[str, list[dict]],
         own: re.Pattern[str]) -> int:
    """Every checkout of `projects`; one failure never stops the rest. The exit code."""
    code = 0
    for project in projects:
        if project.checkout is None:
            continue
        try:
            checkouts = [project.checkout, *project.worktrees]
        except Exception as exc:  # noqa: BLE001 -- a `worktree_dir` that names no folder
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
                print(f"sync_pieces: {checkout / SETTINGS}: {sync_checkout(checkout, blocks, own)}")
            except Exception as exc:  # noqa: BLE001 -- whatever it is, the next checkout still runs
                code = 1
                print(f"sync_pieces: {checkout / SETTINGS}: skipped, {exc}", file=sys.stderr)
    return code


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    which = parser.add_mutually_exclusive_group(required=True)
    which.add_argument("--all", action="store_true", help="every registered repo with a checkout")
    which.add_argument("--project", type=Path, help="the main checkout of one registered repo")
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
            blocks, own = wanted()
            projects = manifest.load()
            if args.project:
                projects = [p for p in projects if p.checkout == args.project.expanduser().resolve()]
                if not projects:
                    print(f"sync_pieces: {args.project} is not a registered checkout", file=sys.stderr)
                    return 1
            return sync(projects, blocks, own)
    except (Invalid, manifest.ManifestError) as exc:
        print(f"sync_pieces: nothing written: {exc}", file=sys.stderr)
        return 2


if __name__ == "__main__":
    raise SystemExit(main())
