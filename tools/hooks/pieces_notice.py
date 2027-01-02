#!/usr/bin/env python3
"""SessionStart: say so when forge's pieces are missing here (harmonic-forge#2220).

`sync_pieces.py` writes forge's hook lines and permission rules into each registered
repo's untracked settings. When those are lost, or a second clone of a registered repo
was never registered, a plain session starts with no pieces and no forge hook to say so.
This one lives in the user settings file, so it still runs. It prints one line when the
session's checkout is

- registered, and its hook lines or permission rules are not what the sync would
  leave there, or the sync cannot say what that is (`lane_hook_overlay` is not
  declared, or a manifest is invalid), or
- not registered, and has the git origin of a repo that is. An origin is read only
  through `manifest_git.origin_of`: a GitHub URL in a form it refuses (a user name
  in it, an SSH host alias) is not recognized, and the clone gets no line.

"What the sync would leave" is the sync's own `merged`, so the two agree on what a
healthy file holds. The sync can still refuse to write a file, and says why. The
order of an event's blocks is ignored: `merged` moves forge's blocks last, which a
hook the user added after them does not make missing.

It is silent in a session the lane launcher started (`LANE` and `LANE_AGENT` both
set), which gets its hooks from the launcher, and on `resume`, `fork` and
`compact`. It never blocks: any failure exits 0 with one line on stderr. It cannot
speak when `disableAllHooks` is set. The settings entry and its install are in
`user_pieces_notice.json`.
"""
from __future__ import annotations

import json
import os
import shlex
import sys
from pathlib import Path

ONBOARD = Path(__file__).resolve().parents[1] / "onboard"


def notice(cwd: str) -> str | None:
    """The line for a session started in `cwd`, or None when there is nothing to say."""
    import manifest
    import manifest_git
    import sync_pieces

    root = manifest_git.checkout_root(Path(cwd))
    if root is None:
        return None
    main = manifest_git.main_checkout(root)
    projects = manifest.load()
    sync = f"python3 {shlex.quote(str(sync_pieces.FORGE_ROOT))}/tools/onboard/sync_pieces.py --project "
    here = next((p for p in projects if p.checkout == main), None)
    if here is None:
        try:
            origin = manifest_git.origin_of(main)
        except manifest.ManifestError:
            return None  # no origin, or one that forge's registry could not hold
        twin = next((p for p in projects if p.repo == origin), None)
        if twin is None:
            return None
        # The sync also keeps a separate clone that stands at a lane path.
        if twin.checkout and twin.checkout.is_dir() and {root, main} & set(twin.worktrees):
            here = twin
    if here:
        checkout = root if root != main and root in here.worktrees else main
        path = checkout / sync_pieces.SETTINGS
        settings = json.loads(path.read_bytes()) if path.exists() else {}
        try:
            source = sync_pieces.Source(projects)
        except sync_pieces.Invalid as exc:
            return (f"Forge cannot keep its hook lines and permission rules up to date in {checkout}: "
                    f"{'; '.join(str(exc).splitlines())}")
        healthy = sync_pieces.merged(settings, source.wanted(here, checkout), source.owns)
        new, old = healthy["hooks"], settings.get("hooks", {})
        if healthy.get("permissions") == settings.get("permissions") and old.keys() == new.keys() and all(
                len(old[e]) == len(new[e]) and all(b in new[e] for b in old[e])
                and all(b in old[e] for b in new[e]) for e in new):
            return None
        return (f"Forge's hook lines or permission rules are missing or out of date in {checkout}. "
                f"To restore them, or see why the sync skips this file, run: {sync}{shlex.quote(str(here.checkout))}")
    line = (f"Forge: {main} is a clone of {origin} that is not registered, so forge's "
            "sync does not keep its hook lines here.")
    work = f" Work in the registered checkout, {twin.checkout}"
    if twin.checkout == sync_pieces.FORGE_ROOT:
        return f"{line}{work}."  # the sync runs only from the registered forge root
    choice = f"{work}, or register" if twin.checkout and twin.checkout.is_dir() else " Register"
    return (f"{line}{choice} this one: set `path` for {twin.name} in projects.toml "
            f"to {main}, then run: {sync}{shlex.quote(str(main))}")


def main() -> int:
    try:
        payload = json.load(sys.stdin)
        if payload.get("source") not in ("startup", "clear"):
            return 0
        if os.environ.get("LANE") and os.environ.get("LANE_AGENT"):
            return 0
        sys.path.insert(0, str(ONBOARD))
        line = notice(payload["cwd"])
        if line:
            print(json.dumps({"systemMessage": line, "hookSpecificOutput": {
                "hookEventName": "SessionStart", "additionalContext": line}}))
    except Exception as exc:  # a notice never fails a session start
        print(f"pieces_notice: {type(exc).__name__}: {exc}: nothing checked", file=sys.stderr)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
