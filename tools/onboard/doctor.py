#!/usr/bin/env python3
"""`doctor`: is this forge install healthy, seen from one app repo (harmonic-forge#1533).

    python3 <forge>/tools/onboard/doctor.py [--repo DIR] [--json]

Errors, warnings and info print separately, each finding with a fix. The exit is
1 when an error is present, else 0. It writes nothing: no fetch, no index
refresh, no gh token refresh, no bytecode.

It reports the checks it lists, so a clean report does not mean a lane will
launch. The launcher's own environment and agent refusals are out of scope: the
form of GH_ACCT_HOME, a moved XDG_CONFIG_HOME or CLAUDE_CONFIG_DIR, variables or
settings that turn hooks off, agent versions, Codex hook registration, who owns
the Lane 3 policy, and whether a token works. The launcher names each one.

This file imports only what an old Python has. It tests its own interpreter
first and says so, because the checks modules cannot load without `tomllib`:
`doctor_forge_checks.py` (the forge checkout and the machine) and
`doctor_repo_checks.py` (the app repo).
"""
from __future__ import annotations

import argparse
import json
import os
import shlex
import sys
import traceback
from pathlib import Path
from typing import NamedTuple

sys.dont_write_bytecode = True  # before the first forge import
HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE))

MIN_PYTHON = (3, 12)
LEVELS = (("error", "Errors"), ("warning", "Warnings"), ("info", "Info"))


class Finding(NamedTuple):
    """`level` is error, warning or info. `fix` is never empty: a command, the
    next step, or for info a link."""
    level: str
    check: str
    message: str
    fix: str


def own_interpreter() -> Finding | None:
    """The error that keeps the checks from loading, or None."""
    found = "%d.%d" % sys.version_info[:2]
    try:
        import tomllib  # noqa: F401, PLC0415
    except ImportError:
        tomllib = None
    if sys.version_info[:2] >= MIN_PYTHON and tomllib is not None:
        return None
    return Finding("error", "platform",
                   "doctor runs on Python %s at %s; the hooks need %d.%d or later with tomllib"
                   % (found, sys.executable, *MIN_PYTHON),
                   "install Python %d.%d+ ahead on PATH, then rerun" % MIN_PYTHON)


def run_checks(ctx, checks) -> list[Finding]:
    """Every check, each in its own `try`: one that cannot run is an error naming
    it, never silence. A check whose `needs` is missing is skipped, because the
    check that looks for it has already reported it."""
    findings: list[Finding] = []
    for check, needs, function in checks:
        if any(getattr(ctx, name) is None for name in needs):
            continue
        try:
            for level, message, fix in function(ctx):  # one at a time: a raise keeps what came before it
                findings.append(Finding(level, check, message, fix))
        except (Exception, SystemExit) as exc:  # manifest_identity raises SystemExit
            if sys.flags.dev_mode:
                traceback.print_exc()
            findings.append(Finding(
                "error", check, "doctor could not run %s: %s: %s" % (check, type(exc).__name__, exc),
                "%s  # and file the traceback" % shlex.join(
                    ["python3", "-X", "dev", str(HERE / "doctor.py"), "--repo", str(ctx.repo)])))
    return findings


def exit_code(findings: list[Finding]) -> int:
    return 1 if any(f.level == "error" for f in findings) else 0


def as_json(findings: list[Finding]) -> str:
    groups = {name.lower(): [{"check": f.check, "message": f.message, "fix": f.fix}
                             for f in findings if f.level == level] for level, name in LEVELS}
    return json.dumps({**groups, "exit": exit_code(findings)}, indent=2)


def as_text(findings: list[Finding]) -> str:
    lines = []
    for level, name in LEVELS:
        group = [f for f in findings if f.level == level]
        lines.append("%s (%d)" % (name, len(group)))
        for f in group:  # two lines each, whatever the message holds
            lines += ["%s: %s: %s" % (level, f.check, " ".join(f.message.split())), "  fix: " + f.fix]
    return "\n".join(lines)


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Report the health of this forge install. Writes nothing.")
    parser.add_argument("--repo", type=Path, default=Path("."), help="the app repo to check (default: the cwd)")
    parser.add_argument("--json", action="store_true", help="one JSON object instead of text")
    args = parser.parse_args(argv)
    render = as_json if args.json else as_text
    blocked = own_interpreter()
    if blocked is not None:
        print(render([blocked]).encode("ascii", "backslashreplace").decode("ascii"))
        return 1
    import doctor_forge_checks as forge  # noqa: PLC0415 -- these need tomllib
    import doctor_repo_checks as repo  # noqa: PLC0415
    # The caller's folder, git variables and projects.toml are not facts about the install. git exports its
    # variables to a hook or an alias, and the launcher ignores a caller's projects.toml.
    for name in (*forge.manifest_git._GIT_ENV, "GIT_INDEX_FILE", "GIT_OBJECT_DIRECTORY",
                 "GIT_ALTERNATE_OBJECT_DIRECTORIES", "FORGE_PROJECTS_MANIFEST"):
        os.environ.pop(name, None)
    try:
        ctx = forge.Context(args.repo)
    except OSError as exc:  # a deleted caller's folder and a relative --repo, or an unreadable one
        blocked = Finding("error", "config", "doctor could not start: %s" % exc,
                          "correct what the message names, or cd to your app checkout, then rerun")
        forge.fo._emit(render([blocked]), sys.stdout)
        return 1
    if ctx.root is not None:
        os.environ["FORGE_PROJECTS_MANIFEST"] = str(ctx.root / "projects.toml")
    if ctx.repo_root is not None:  # a version manager's python3 depends on the folder
        os.chdir(ctx.repo_root)
    findings = run_checks(ctx, forge.ROOT_CHECKS + repo.CHECKS + forge.CHECKS)
    forge.fo._emit(render(findings), sys.stdout)
    return exit_code(findings)


if __name__ == "__main__":
    sys.exit(main())
