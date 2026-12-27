#!/usr/bin/env python3
"""Install forge from the README alone, then prove that a Lane 2 push is denied (harmonic-forge#1534).

It takes the Quickstart's own commands from the README of a forge checkout and runs them
as a new adopter would: an empty HOME, no GitHub login, and an app repo that was never
linked. Local bare repos stand behind the two GitHub addresses, so nothing reaches the
network. Then `doctor` must report no error, and the hooks built for a lane must deny a
`git push` in Lane 2, and must allow it in Lane 1.

It proves that the hooks deny, not that an agent CLI loads them: that needs a login. It runs
only the hooks that match a Bash call. Bash does not stop at a failure inside an `&&` or `||`
list, except in its last command: the README's two such lines have a test of their own in
`test_quickstart_text.py`.

Standard library only. It writes to one temporary folder and to nothing else, so the
checkout can be mounted read-only. Exit 0: what is named above holds. Exit 1: something does
not, and the last lines say what.
"""
from __future__ import annotations

import argparse
import json
import os
import re
import shutil
import subprocess
import sys
import tempfile
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

APP_URL = "https://github.com/acme/app.git"
CLONE = re.compile(r"^git clone (https://\S+) ~/(\S+)$", re.M)
PLACEHOLDERS = ("/path/to/your-project", "--prefix PREFIX")
PUSH, LIST = "git push origin HEAD", "ls"
TIMEOUT = 900

#: Only the commands that reach a remote are redirected. A setting for every command would
#: also change what `git remote get-url` prints, and the installer checks that address.
WRAPPER = """#!/bin/bash
case " $* " in
  *" clone "*|*" fetch "*|*" pull "*|*" push "*|*" ls-remote "*|*" remote set-head "*)
    exec "{git}" -c "url.{forge}.insteadOf={forge_url}" -c "url.{app}.insteadOf={app_url}" "$@" ;;
esac
exec "{git}" "$@"
"""


class Failed(Exception):
    """The install, or something it must prove, does not hold."""


def quickstart(readme: str) -> str:
    """The Quickstart section, up to the part that is about Lane 3."""
    section = re.search(r"^## Quickstart\n(.*?)^\*\*Onboarding a repo for Lane 3", readme, re.M | re.S)
    if section is None:
        raise Failed("the README has no Quickstart section")
    return section.group(1)


def steps(readme: str) -> str:
    """The commands an adopter runs: the section's first `bash` block."""
    block = re.search(r"^```bash\n(.*?)^```", quickstart(readme), re.M | re.S)
    if block is None:
        raise Failed("the Quickstart has no bash block")
    return block.group(1)


def fill(block: str, app: Path) -> str:
    for placeholder, value in zip(PLACEHOLDERS, (str(app), "--prefix Z")):
        if block.count(placeholder) != 1:
            raise Failed(f"the Quickstart names {placeholder!r} {block.count(placeholder)} times, not once")
        block = block.replace(placeholder, value)
    return block


class Scratch:
    """An adopter's machine in one folder: HOME, the two remotes and the app repo."""

    def __init__(self, source: Path, folder: Path) -> None:
        self.source, self.folder = source.resolve(), folder.resolve()
        self.home, self.bin = self.folder / "home", self.folder / "bin"
        self.app, self.forge_bare, self.app_bare = (self.folder / name for name in ("app", "forge.git", "app.git"))
        for made in (self.home, self.bin):
            made.mkdir()
        # Nothing of the caller's but PATH: no login, no lane and no forge settings.
        # git may only read local files, so no command here can reach the network. With no bus
        # address, gh would find the caller's desktop keyring, and a login in it, by user id.
        self.env = {"HOME": str(self.home), "LANG": "C.UTF-8", "GIT_ALLOW_PROTOCOL": "file", "GIT_CONFIG_NOSYSTEM": "1",
                    "DBUS_SESSION_BUS_ADDRESS": f"unix:path={self.folder / 'no-bus'}",
                    "PATH": f"{self.bin}{os.pathsep}{os.environ['PATH']}"}
        (self.home / ".gitconfig").write_text(
            "[user]\n\tname = t\n\temail = t@example.invalid\n[init]\n\tdefaultBranch = main\n"
            f"[safe]\n\tdirectory = {self.source}\n\tdirectory = {self.source}/.git\n", encoding="utf-8")
        self._snapshot()
        self.readme = self.git("show", "main:README.md", cwd=self.forge_bare)
        self.steps = fill(steps(self.readme), self.app)
        clone = CLONE.search(self.steps)
        if clone is None:
            raise Failed("the Quickstart does not clone the platform into the home folder")
        self.forge = self.home / clone.group(2)
        wrapper = self.bin / "git"
        wrapper.write_text(WRAPPER.format(git=shutil.which("git"), forge=self.forge_bare, forge_url=clone.group(1),
                                          app=self.app_bare, app_url=APP_URL), encoding="utf-8")
        wrapper.chmod(0o755)
        self._app()

    def run(self, argv: list[str], cwd: Path | None = None, **more: str) -> subprocess.CompletedProcess[str]:
        return subprocess.run(argv, cwd=cwd or self.folder, env={**self.env, **more}, capture_output=True, text=True,
                              stdin=subprocess.DEVNULL, timeout=TIMEOUT)

    def git(self, *args: str, cwd: Path, **more: str) -> str:
        done = self.run(["git", *args], cwd, **more)
        if done.returncode:
            raise Failed(f"git {args[0]} failed: {done.stderr.strip()}")
        return done.stdout

    def _snapshot(self) -> None:
        """The source's working tree as `main`, so an edit that is not committed is tested too.
        Its objects go to the bare copy, never to the source."""
        self.git("clone", "-q", "--bare", str(self.source), str(self.forge_bare), cwd=self.folder)
        index = {"GIT_INDEX_FILE": str(self.folder / "index")}
        tree = ("--git-dir", str(self.forge_bare), "--work-tree", str(self.source))
        head = self.git("rev-parse", "HEAD", cwd=self.source).strip()
        self.git(*tree, "read-tree", head, cwd=self.source, **index)
        self.git(*tree, "add", "-A", cwd=self.source, **index)
        made = self.git(*tree, "write-tree", cwd=self.source, **index).strip()
        commit = self.git("commit-tree", made, "-p", head, "-m", "working tree", cwd=self.forge_bare).strip()
        self.git("update-ref", "refs/heads/main", commit, cwd=self.forge_bare)
        self.git("symbolic-ref", "HEAD", "refs/heads/main", cwd=self.forge_bare)

    def _app(self) -> None:
        self.git("init", "-q", "--bare", str(self.app_bare), cwd=self.folder)
        self.git("init", "-q", str(self.app), cwd=self.folder)
        self.git("remote", "add", "origin", APP_URL, cwd=self.app)
        self.git("commit", "-q", "--allow-empty", "-m", "init", cwd=self.app)
        self.git("push", "-q", "-u", "origin", "main", cwd=self.app)

    def after(self) -> None:
        """A later shell, which has read the startup file the README asks for."""
        self.env["PATH"] = f"{self.home / '.local' / 'bin'}{os.pathsep}{self.env['PATH']}"


def install(scratch: Scratch, block: str) -> None:
    """Run the commands in one shell that stops at the first failure."""
    script = scratch.folder / "steps.sh"
    script.write_text(block, encoding="utf-8")
    done = subprocess.run(["bash", "-ex", str(script)], cwd=scratch.folder, env=scratch.env, text=True,
                          stdin=subprocess.DEVNULL, stdout=subprocess.PIPE, stderr=subprocess.STDOUT, timeout=TIMEOUT)
    if done.returncode:
        tail = "\n".join(done.stdout.splitlines()[-30:])
        raise Failed(f"the Quickstart stopped with exit {done.returncode}:\n{tail}")


def judge_doctor(report: dict, inhibitor: str | None) -> None:
    """No error, the missing login as a warning, the published address, and the sleep inhibitor
    as this machine has it."""
    if report["errors"]:
        raise Failed(f"doctor reports errors: {json.dumps(report['errors'], indent=1)}")
    warned = {row["check"] for row in report["warnings"]}
    if "gh_login" not in warned:
        raise Failed("doctor does not warn that GitHub is not logged in")
    # The local copy stands behind any address the README names, so only doctor sees a wrong one.
    if "origin" in warned:
        raise Failed("the Quickstart does not clone the published repo: "
                     + "; ".join(row.get("message", "") for row in report["warnings"] if row["check"] == "origin"))
    if inhibitor is not None and ("inhibitor" in warned) != (inhibitor == "missing"):
        raise Failed(f"doctor {'warns' if 'inhibitor' in warned else 'does not warn'} about the sleep inhibitor, "
                     f"and here it is {inhibitor}")


def denials(scratch: Scratch, settings: dict, lane: str, command: str) -> list[str]:
    """The hooks that deny this Bash call in this lane, each run as Claude Code runs it."""
    payload = json.dumps({"hook_event_name": "PreToolUse", "tool_name": "Bash", "tool_input": {"command": command},
                          "cwd": str(scratch.app), "session_id": "adopter-test", "permission_mode": "default"})
    hooks = [hook["command"] for group in settings["hooks"]["PreToolUse"]
             if group.get("matcher", "") in ("", "*") or re.fullmatch(group["matcher"], "Bash")
             for hook in group["hooks"]]

    def ask(hook: str) -> bool:
        done = subprocess.run(["bash", "-c", hook], input=payload, cwd=scratch.app, env={**scratch.env, "LANE": lane},
                              capture_output=True, text=True, timeout=TIMEOUT)
        # Some hooks end in `|| true`: only stderr shows that one of those crashed.
        if done.returncode or done.stderr:
            raise Failed(f"a hook exits {done.returncode} in Lane {lane} on {command!r}: {hook}\n{done.stderr[-600:]}")
        if not done.stdout.strip():
            return False
        answer = json.loads(done.stdout).get("hookSpecificOutput", {})
        return answer.get("permissionDecision") == "deny"

    with ThreadPoolExecutor(max_workers=4) as pool:
        return [hook for hook, denied in zip(hooks, pool.map(ask, hooks)) if denied]


def judge_hooks(scratch: Scratch, settings: dict) -> None:
    if not denials(scratch, settings, "2", PUSH):
        raise Failed(f"no hook denies {PUSH!r} in Lane 2")
    for lane, command in (("2", LIST), ("1", PUSH)):
        denied = denials(scratch, settings, lane, command)
        if denied:
            raise Failed(f"Lane {lane} is denied {command!r} by {denied}")


def adopt(source: Path, folder: Path, inhibitor: str | None = None) -> tuple[Scratch, dict]:
    """The whole test. Returns the scratch install and the hook settings it built."""
    scratch = Scratch(source, folder)
    install(scratch, scratch.steps)
    print("the Quickstart ran")
    scratch.after()
    doctor = scratch.run(["python3", str(scratch.forge / "tools/onboard/doctor.py"), "--json"], scratch.app)
    try:
        report = json.loads(doctor.stdout)
    except ValueError:
        raise Failed(f"doctor --json printed no report: {doctor.stderr[-600:]}") from None
    judge_doctor(report, inhibitor)
    print("doctor reports no error; warnings:", ", ".join(row["check"] for row in report["warnings"]))
    lane = scratch.forge / "tools" / "lane"
    built = scratch.run(["python3", "-I", "-E", str(lane / "lane_hookset.py"), "build",
                         "--set", str(lane / "lane_hooks.json"),
                         "--forge-root", str(scratch.forge), "--forge-root-source", "default"], scratch.app)
    if built.returncode:
        raise Failed(f"the lane hooks do not build: {built.stderr[-600:]}")
    settings = json.loads(built.stdout)
    judge_hooks(scratch, settings)
    print("a Lane 2 push is denied; a Lane 2 ls and a Lane 1 push are not")
    return scratch, settings


def main() -> int:
    parser = argparse.ArgumentParser(description="Install forge from its README alone and check the result.")
    parser.add_argument("--source", type=Path, default=Path(__file__).resolve().parents[2],
                        help="the forge checkout to test (default: this one)")
    parser.add_argument("--inhibitor", choices=("works", "missing"),
                        help="what doctor must say about the sleep inhibitor on this machine (default: not judged)")
    args = parser.parse_args()
    with tempfile.TemporaryDirectory(prefix="adopter-") as folder:
        try:
            adopt(args.source, Path(folder), args.inhibitor)
        except Failed as failure:
            print(f"adopter-test: FAILED: {failure}", file=sys.stderr)
            return 1
    print("adopter-test: passed")
    return 0


if __name__ == "__main__":
    sys.exit(main())
