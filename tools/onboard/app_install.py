#!/usr/bin/env python3
"""Install forge into one app repo (harmonic-forge#1535).

    python3 <forge>/tools/onboard/app_install.py --prefix LETTER [--name NAME] [--repo DIR]
    python3 <forge>/tools/onboard/app_install.py --migrate [--repo DIR]

In the repo's main checkout it writes `.claude/forge.toml`, a pointer to the
forge's rules in the agent entrypoints, and an empty gate-adapter slot. Then it
links the launchers, creates the lane worktrees and runs `doctor`. A second run
changes nothing.

`--migrate` is for a repo `projects.toml` registers: it copies that entry into
`.claude/forge.toml`. It never writes `projects.toml`, and the entry must stay.

It creates files and appends to entrypoints. It overwrites nothing. Everything
is worked out before the first write, so a refusal (exit 2) leaves the repo as
it was. Exit 1 means the files are in place and an install step or `doctor`
reported a failure.

An existing `.claude/forge.toml` is never read here: `manifest_overlay.py` limits
who may read one, and `doctor`, which may, judges it at the end.
"""
from __future__ import annotations

import argparse
import json
import os
import re
import subprocess
import sys
import tomllib
from pathlib import Path

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE))
import forge_onboard as fo  # noqa: E402
import forge_onboard_install as foi  # noqa: E402
import manifest  # noqa: E402
import manifest_git  # noqa: E402
import manifest_slots  # noqa: E402
from manifest_protocol import ManifestError  # noqa: E402

CONFIG = Path(".claude") / "forge.toml"
SLOT = Path(".claude") / "gate-adapter.json"
ENTRYPOINTS = ("CLAUDE.md", "AGENTS.md")
SLOT_SCHEMA = HERE.parents[1] / "schemas" / "gate-adapter.schema.json"
#: What `manifest_overlay` refuses in a `forge.toml`.
NOT_MIGRATED = ("path", "worktree_dir", "token_exception")
#: An entrypoint holding this text already points at the rules.
POINTER = b"rules/universal-agent.md"
SECTION = b"""## Harmonic Forge

This repo follows the rules in the Harmonic Forge checkout, which is at
`$HARMONIC_FORGE_ROOT`, or `~/harmonic-forge` when that is not set. Read both
files there before you start work:

- `rules/universal-agent.md`: the rules every agent follows
- `3-lane-protocol.md`: how an issue moves through the three lanes
"""


class Refused(Exception):
    """The install could not start. Nothing was written."""


def say(line: str) -> None:
    fo._emit(line, sys.stdout)


def settle_environment() -> None:
    """As `doctor` does: git's variables and the caller's own `projects.toml` are
    not facts about the install. Raises InstallError when no forge root is found."""
    for name in (*manifest_git._GIT_ENV, "GIT_INDEX_FILE", "GIT_OBJECT_DIRECTORY",
                 "GIT_ALTERNATE_OBJECT_DIRECTORIES", "FORGE_PROJECTS_MANIFEST"):
        os.environ.pop(name, None)
    os.environ["FORGE_PROJECTS_MANIFEST"] = str(foi.install_source() / "projects.toml")


def find_repo(start: Path) -> tuple[Path, str]:
    """`(main checkout, owner/name)` for the repo `start` is in."""
    root = manifest_git.checkout_root(start)
    if root is None:
        raise Refused(f"{start} is not inside a git checkout; cd to your app repo, or pass --repo")
    main = manifest_git.main_checkout(root)
    return main, manifest_git.origin_of(main)


# --- .claude/forge.toml ----------------------------------------------------

def _toml_table(name: str, table: dict) -> list[str]:
    """`table` as TOML lines. A JSON string, bool, number or list of strings is
    also TOML; `render` reads the result back, so a value that is not is refused."""
    def key(text: str) -> str:
        return text if re.fullmatch(r"[A-Za-z0-9_-]+", text) else json.dumps(text, ensure_ascii=False)

    lines = [f"[{name}]"]
    lines += [f"{key(k)} = {json.dumps(v, ensure_ascii=False, default=str)}"
              for k, v in table.items() if not isinstance(v, dict)]
    for k, v in table.items():
        if isinstance(v, dict):
            lines += ["", *_toml_table(f"{name}.{key(k)}", v)]
    return lines


def render(project: dict) -> bytes:
    """`forge.toml` holding exactly `project`, proved by reading it back."""
    text = "\n".join(_toml_table("project", project)) + "\n"
    try:
        same = tomllib.loads(text) == {"project": project}
    except tomllib.TOMLDecodeError:
        same = False
    if not same:
        raise Refused(f"cannot write these values as TOML: {project!r}")
    return text.encode("utf-8")


def _require_own_checkout(main: Path, repo: str, projects: list[manifest.Project]) -> None:
    """A `forge.toml` loads only where `projects.toml` agrees which repo this folder is."""
    for p in projects:
        if (p.repo == repo) != (p.checkout == main):
            raise Refused(f"projects.toml registers {p.repo} at {p.checkout}, and this is {repo} at {main}; "
                          "a forge.toml here would be refused")


def _new_project(main: Path, repo: str, name: str | None, prefix: str | None) -> dict:
    """The four keys that register a repo no `projects.toml` entry names."""
    owner, _, basename = repo.partition("/")
    if owner.casefold() in manifest_slots.declared():
        raise Refused(f"projects.toml already names the account {owner}, so {repo} must be registered there "
                      "with a [[project]] entry, not by its own forge.toml")
    if not prefix:
        raise Refused(f"nothing registers {repo} yet; pass --prefix with one letter for its issue numbers")
    project = {"name": name or basename, "prefix": prefix, "repo": repo, "account": owner}
    entries = manifest.raw_entries(manifest.manifest_path())
    for key in ("name", "prefix"):
        taken = sorted({str(e.get(key)) for e in entries}, key=str.casefold)
        if project[key].casefold() in (t.casefold() for t in taken):
            raise Refused(f"projects.toml already uses the {key} {project[key]!r}; pass another --{key} "
                          f"(taken: {', '.join(taken)})")
    manifest.build_projects([*entries, {**project, "path": str(main)}], str(main / CONFIG))  # the loader's own rules
    return project


def plan_config(main: Path, repo: str, args: argparse.Namespace) -> tuple[bytes | None, str]:
    """`(content, "")`, or `(None, why nothing is written)`."""
    if os.path.lexists(main / CONFIG):
        return None, "already there"
    projects = manifest.load()
    index = next((i for i, p in enumerate(projects) if p.repo == repo), None)
    if index is None:
        if args.migrate:
            raise Refused(f"projects.toml has no entry for {repo} to migrate; drop --migrate and pass --prefix")
        project = _new_project(main, repo, args.name, args.prefix)
    elif args.migrate:
        entry = manifest.raw_entries(manifest.manifest_path())[index]  # `load` keeps this order
        project = {k: v for k, v in entry.items() if k not in NOT_MIGRATED}
    else:
        return None, "not written: projects.toml registers this repo (--migrate copies that entry here)"
    _require_own_checkout(main, repo, projects)
    return render(project), ""


# --- The rules pointer and the adapter slot --------------------------------

def plan_pointers(main: Path) -> tuple[list[tuple[Path, bytes]], list[str]]:
    """`(sections to append, entrypoints that already point at the rules)`."""
    owed: list[tuple[Path, bytes]] = []
    pointed: list[str] = []
    seen: set[tuple[int, int]] = set()
    for name in ENTRYPOINTS:
        path = main / name
        if not os.path.lexists(path):
            continue
        if not path.resolve().is_relative_to(main):
            raise Refused(f"{path} is a link to {path.resolve()}, outside this repo; point it inside, then rerun")
        info = path.stat()
        if (info.st_dev, info.st_ino) in seen:  # two names for one file
            continue
        seen.add((info.st_dev, info.st_ino))
        data = path.read_bytes()
        if POINTER in data:
            pointed.append(name)
        else:
            gap = b"" if not data else b"\n" if data.endswith(b"\n") else b"\n\n"
            owed.append((path, gap + SECTION))
    if not seen:
        owed.append((main / ENTRYPOINTS[0], SECTION))
    return owed, pointed


def plan_slot(main: Path, repo: str) -> tuple[bytes | None, str]:
    """`(content, "")`, or `(None, why nothing is written)`."""
    if os.path.lexists(main / SLOT):
        return None, "already there"
    project = manifest.by_repo().get(repo)
    if project is not None and project.protocol is not None and project.protocol.runs_lane3:
        return None, ("not written: projects.toml says this repo runs Lane 3, so it declares its own adapter "
                      "or needs_gate_adapter = false")
    schema = json.loads(SLOT_SCHEMA.read_text(encoding="utf-8"))["$id"]
    return (json.dumps({"$schema": schema}, indent=2) + "\n").encode("utf-8"), ""


def _require_real_claude_dir(main: Path) -> None:
    folder = main / ".claude"
    if os.path.lexists(folder) and (folder.is_symlink() or not folder.is_dir()):
        raise Refused(f"{folder} is not a real folder, and forge reads no config through a link; replace it, then rerun")


# --- The run ---------------------------------------------------------------

def create(path: Path, content: bytes) -> None:
    path.parent.mkdir(exist_ok=True)
    with open(path, "xb") as handle:  # x: a file that appeared since the plan is not overwritten
        handle.write(content)


def install_lanes(main: Path) -> int:
    """The launchers and the lane worktrees; 0 or 1."""
    try:
        checks, code = foi.install(main)
    except foi.InstallError as exc:  # the dry run passed, then the machine or origin changed
        say(f"launchers and worktrees: FAILED: {exc}")
        return 1
    for check in checks:
        say(check.line())
    return code


def run_doctor(main: Path) -> int:
    say("")
    sys.stdout.flush()
    return subprocess.run([sys.executable, str(HERE / "doctor.py"), "--repo", str(main)],
                          cwd=main, stdin=subprocess.DEVNULL, check=False).returncode


def run(args: argparse.Namespace) -> int:
    settle_environment()
    main, repo = find_repo(Path(os.path.abspath(args.repo)))
    _require_real_claude_dir(main)
    config, config_note = plan_config(main, repo, args)
    pointers, pointed = plan_pointers(main)
    slot, slot_note = plan_slot(main, repo)
    foi.install(main, dry_run=True)  # its refusals come before the first write

    say(f"{repo} at {main}")
    written = []
    for relative, content, note in ((CONFIG, config, config_note), (SLOT, slot, slot_note)):
        if content is not None:
            create(main / relative, content)
            written.append(str(relative))
        say(f"{relative}: {note or 'written'}")
    for path, section in pointers:
        with open(path, "ab") as handle:
            handle.write(section)
        written.append(path.name)
        say(f"{path.name}: rules pointer written")
    for name in pointed:
        say(f"{name}: rules pointer already there")
    if config is not None and args.migrate:
        say("Keep this repo's entry in projects.toml: the lanes still read it there.")
    if written:
        say(f"Commit these to the repo: {' '.join(written)}")
    failed = install_lanes(main)
    return 1 if run_doctor(main) or failed else 0


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Install forge into one app repo. Safe to run again.")
    parser.add_argument("--repo", type=Path, default=Path("."), help="the app repo (default: the cwd)")
    parser.add_argument("--name", help="its short name (default: the origin's repo name)")
    parser.add_argument("--prefix", help="one letter for its issue numbers; required for a new repo")
    parser.add_argument("--migrate", action="store_true",
                        help="copy the repo's projects.toml entry into .claude/forge.toml")
    try:
        return run(parser.parse_args(argv))
    except (Refused, ManifestError, foi.InstallError, OSError, UnicodeDecodeError) as exc:
        fo._emit(f"app-install: {exc}", sys.stderr)
        return 2


if __name__ == "__main__":
    sys.exit(main())
