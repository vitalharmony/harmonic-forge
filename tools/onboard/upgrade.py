#!/usr/bin/env python3
"""`upgrade`: move this forge checkout from one release tag to another (harmonic-forge#1536).

    python3 <forge>/tools/onboard/upgrade.py [TAG] [--verify-only] [--repo DIR]

TAG is `vX.Y.Z`; without it, the newest release on origin. The checkout must sit
detached at a release tag with no tracked changes. After the switch it relinks
the launchers for the app repo DIR and runs `doctor` there, both from the new
version and in new processes, because this one still holds the old modules. The
last line names the command that goes back. `forge-previous-tag` in the forge's git
folder holds the tag the last attempted move started from, written just before the
switch. At the target already, it relinks and runs `doctor` again; after a run that
stopped partway, the tag to go back to is in that file.

`--verify-only` reads the names of origin's tags and writes nothing. A local tag that
differs from origin's tag of that name stops only the real run, at its fetch. Exit 0
is done or nothing to do, 1 a git, installer or doctor failure, 2 a refusal with HEAD
where it was.
Nothing runs this command by itself.
"""
from __future__ import annotations

import argparse
import os
import shlex
import subprocess
import sys
from pathlib import Path

sys.dont_write_bytecode = True  # before the first forge import
HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE))
import doctor  # noqa: E402

SCRIPT = "tools/onboard/upgrade.py"
RECORD = "forge-previous-tag"
GIT_SECONDS = 600


class Refused(Exception):
    """Exit 2: HEAD has not moved."""


class Failed(Exception):
    """Exit 1: git's own message."""


def under_mise() -> bool:
    return os.environ.get("MISE_TASK_NAME") == "upgrade"


def git(forge, root: Path, *args: str) -> str:
    proc = forge.run(["git", "-C", str(root), *args], timeout=GIT_SECONDS)
    if proc.returncode != 0:
        raise Failed(f"git {args[0]} failed: {forge.fo._why(proc)}")
    return proc.stdout


def released(forge, root: Path) -> list[str]:
    """Origin's release tags, oldest first. It writes nothing."""
    lines = git(forge, root, "ls-remote", "--tags", "--refs", "origin").splitlines()
    return forge.versions([line.partition("refs/tags/")[2] for line in lines])


def refuse_checkout(forge, ctx, known: list[str]) -> None:
    """What must hold before anything is written."""
    if ctx.repo_root is None:
        raise Refused(f"{ctx.repo} is not in a git checkout; name your app repo with --repo")
    if ctx.repo_root.resolve() == ctx.root.resolve():
        raise Refused(f"{ctx.repo} is the forge checkout itself; name your app repo with --repo")
    on = forge.branch(ctx.root)
    if on is not None:
        raise Refused(f"{ctx.root} is on branch {on}, not at a release tag. To follow releases, first run: "
                      f"{ctx.switch(known[-1])}")
    if ctx.head_tag not in known:
        at = f"{ctx.head_tag}, which origin has not released" if ctx.head_tag else "a commit with no release tag"
        raise Refused(f"{ctx.root} is detached at {at}. To go to a release, first run: "
                      f"{ctx.switch(known[-1])}")
    for _level, message, _fix in forge.checkout_clean(ctx):
        raise Refused(f"{message}. Commit or stash them first")


def pick(forge, tag: str | None, known: list[str]) -> str:
    if tag is None:
        return known[-1]
    if not forge.versions([tag]):
        raise Refused(f"{tag!r} is not a release tag of the form vX.Y.Z")
    if tag not in known:
        raise Refused(f"origin has no release {tag}; the newest is {known[-1]}")
    return tag


def changes(forge, ctx, target: str) -> list[str]:
    """The subjects between the two tags, headed by which way the move goes."""
    older, newer = forge.versions([ctx.head_tag, target])
    subjects = git(forge, ctx.root, "log", "--first-parent", "--format=%s", f"refs/tags/{older}..refs/tags/{newer}")
    head = "added" if newer == target else "removed"
    return [f"{head}:", *(f"  {line}" for line in subjects.splitlines())]


def move(forge, root: Path, current: str, target: str, say) -> None:
    """Record `current`, then switch: stopped anywhere, a moved HEAD has the right record.
    HEAD decides whether it moved: git also fails when only a post-checkout hook did. The
    full ref name keeps a branch of that name out."""
    folder = git(forge, root, "rev-parse", "--path-format=absolute", "--git-common-dir").rstrip("\n")
    (Path(folder) / RECORD).write_text(current + "\n", encoding="utf-8")
    try:
        git(forge, root, "switch", "--detach", f"refs/tags/{target}")
    except Failed as exc:
        head, wanted = (git(forge, root, "rev-parse", name) for name in ("HEAD", f"refs/tags/{target}^{{commit}}"))
        if head != wanted:
            raise
        say(f"upgrade: {exc}\nupgrade: the checkout did move to {target}; going on", sys.stderr)


def finish(ctx) -> bool:
    """The new version's installer, then its `doctor`; True when both passed."""
    env = {**os.environ, "PYTHONDONTWRITEBYTECODE": "1"}
    if under_mise():
        env["MISE_TASK_NAME"] = "doctor"  # `doctor` then knows that mise chose the python3 on PATH
    codes = [subprocess.run([sys.executable, str(ctx.root / "tools" / "onboard" / name), *flags,
                             "--repo", str(ctx.repo)], env=env, stdin=subprocess.DEVNULL, check=False).returncode
             for name, flags in (("forge_onboard.py", ["--install"]), ("doctor.py", []))]
    return not any(codes)


def upgrade(forge, ctx, tag: str | None, verify_only: bool, say) -> int:
    if ctx.root is None:
        raise Refused(ctx.root_error)
    if HERE.parents[1] != ctx.root.resolve():
        raise Refused(f"this script is not in the installed forge checkout; run {ctx.root / SCRIPT}")
    known = released(forge, ctx.root)
    if not known:
        raise Refused("origin has no release tag")
    refuse_checkout(forge, ctx, known)
    current, target = ctx.head_tag, pick(forge, tag, known)
    if not verify_only:  # git refuses here when a local tag is not origin's tag of that name
        git(forge, ctx.root, "fetch", "--tags", "origin")
    if target == current:
        say(f"already at {current}")
        return 0 if verify_only or finish(ctx) else 1
    say(f"current: {current}\ntarget: {target}")
    if target not in git(forge, ctx.root, "tag", "--list").split():
        say(f"{target} is not in this clone yet: what changed, and whether {target} has this command, "
            "are known only after the fetch")
        return 0
    if forge.run(["git", "-C", str(ctx.root), "cat-file", "-e", f"refs/tags/{target}:{SCRIPT}"]).returncode != 0:
        raise Refused(f"{target} has no {SCRIPT}, so it could not come back. To go there by hand, run: "
                      f"{ctx.switch(target)}")
    say("\n".join(changes(forge, ctx, target)))
    if verify_only:
        return 0
    move(forge, ctx.root, current, target, say)
    say(f"now at {target}")
    passed = finish(ctx)
    say("to go back: " + shlex.join(["python3", str(ctx.root / SCRIPT), current, "--repo", str(ctx.repo)]))
    return 0 if passed else 1


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Move this forge checkout to another release tag.")
    parser.add_argument("tag", nargs="?", metavar="TAG", help="vX.Y.Z (default: the newest release on origin)")
    parser.add_argument("--verify-only", action="store_true", help="say what would change; write nothing")
    parser.add_argument("--repo", type=Path, default=Path("."), help="your app repo (default: the cwd)")
    args = parser.parse_args(argv)
    blocked = doctor.own_interpreter()
    if blocked is not None:
        print("upgrade: %s; %s" % (blocked.message, blocked.fix), file=sys.stderr)
        return 1
    import doctor_forge_checks as forge  # noqa: PLC0415 -- it needs tomllib
    for name in (*forge.manifest_git._GIT_ENV, "GIT_INDEX_FILE", "GIT_OBJECT_DIRECTORY",
                 "GIT_ALTERNATE_OBJECT_DIRECTORIES", "FORGE_PROJECTS_MANIFEST"):
        os.environ.pop(name, None)  # not facts about the install, as in `doctor`

    def say(text: str, stream=None) -> None:
        stream = stream or sys.stdout
        forge.fo._emit(text, stream)
        stream.flush()  # before a child writes

    try:
        base = Path(os.environ.get("MISE_ORIGINAL_CWD", ".")) if under_mise() else Path(".")
        return upgrade(forge, forge.Context(Path(os.path.abspath(base / args.repo))), args.tag, args.verify_only, say)
    except Refused as exc:
        say(f"upgrade: refused: {exc}", sys.stderr)
        return 2
    except (Failed, RuntimeError, OSError) as exc:
        say(f"upgrade: {exc}", sys.stderr)
        return 1


if __name__ == "__main__":
    sys.exit(main())
