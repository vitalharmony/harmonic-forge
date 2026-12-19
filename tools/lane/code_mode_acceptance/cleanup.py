"""Run paths, the fixture worktree's setup and re-entry check, and cleanup for
the Code Mode acceptance driver (harmonic-forge#1644, handoff spec steps 1, 3,
6 and 8).

Two worktrees of `origin/main` (operator ruling 1, issuecomment-7876019482):
`deep` on `fix/<fixture>-code-mode-fixture` (the Tier-deep fixture issue), for
the model_tier and backstop sessions only, and `standard` on
`fix/1644-code-mode-standard` (Tier standard), for every other session, so
model_tier_gate does not refuse their calls first.

Cleanup stops sessions as `tools/lane/lanes-claude:301-302,333-360` does:
`claude stop` for a background id from `claude agents --json`, SIGTERM then
SIGKILL after 5 s for every process carrying `--session-id <uuid>`, the tmux
sessions killed, then `git worktree remove --force` and `git branch -D`. The
run directory is kept.
"""
from __future__ import annotations

import json
import os
import shlex
import signal
import subprocess
import time
from dataclasses import dataclass
from pathlib import Path

import proc
from builders import CHECKOUT, HERE, Blocked, capture_settings
from screen import tmux_exists

RUN_DIR_NAME = "f1644-run"
WORKTREE_NAMES = {"deep": "f1644-wt-deep", "standard": "f1644-wt"}
STANDARD_ISSUE = 1644  # Tier standard: the standard worktree's branch names it
KINDS = ("deep", "standard")


@dataclass
class Paths:
    scratch: Path

    def worktree(self, kind: str) -> Path:
        return self.scratch / WORKTREE_NAMES[kind]

    @property
    def run_dir(self) -> Path:
        return self.scratch / RUN_DIR_NAME

    @property
    def manifest(self) -> Path:
        return self.run_dir / "run.json"


def branch_name(fixture: int, kind: str = "deep") -> str:
    if kind == "standard":
        return f"fix/{STANDARD_ISSUE}-code-mode-standard"
    return f"fix/{fixture}-code-mode-fixture"


def _branch_exists(branch: str) -> bool:
    return proc.run(["git", "-C", str(CHECKOUT), "rev-parse", "--verify", "--quiet",
                     f"refs/heads/{branch}"]).returncode == 0


def _registered(path: Path) -> bool:
    listing = proc.run(["git", "-C", str(CHECKOUT), "worktree", "list", "--porcelain"]).stdout
    return f"worktree {path}\n" in listing + "\n"


def cleanup_command(scratch: Path, fixture: int) -> str:
    return shlex.join(["python3", str(HERE / "drive.py"), "--scratch", str(scratch),
                       "--fixture-issue", str(fixture), "--cleanup"])


def reentry_problems(paths: Paths, fixture: int, names: list[str]) -> list[str]:
    """Why a run cannot start here (spec step 1), each naming what exists."""
    problems = []
    for kind in KINDS:
        wt, branch = paths.worktree(kind), branch_name(fixture, kind)
        if wt.exists():
            problems.append(f"worktree path {wt} exists")
        if _registered(wt):
            problems.append(f"worktree {wt} is still registered")
        if _branch_exists(branch):
            problems.append(f"branch {branch} exists")
    problems += [f"tmux session {n} exists" for n in names if tmux_exists(n)]
    if paths.manifest.exists():
        problems.append(f"a previous run's {paths.manifest} exists (move it aside to keep it)")
        try:
            old = [s["uuid"] for s in json.loads(paths.manifest.read_text())["sessions"]]
        except (OSError, ValueError, KeyError, TypeError):
            old = []
        if proc.session_pids(old):
            problems.append("a process carrying a previous run's --session-id is alive")
    return problems


def make_worktrees(paths: Paths, fixture: int, spec: dict) -> dict[str, tuple[Path, str]]:
    """Both worktrees; returns kind -> (path, branch)."""
    made = {}
    for kind in KINDS:
        make_worktree(paths, fixture, spec, kind)
        made[kind] = (paths.worktree(kind), branch_name(fixture, kind))
    return made


def make_worktree(paths: Paths, fixture: int, spec: dict, kind: str) -> None:
    """One worktree on its local branch, the fixture and probe files (every
    row reads them from its own session's worktree), and the REPL PostToolUse
    capture in its settings.local.json."""
    wt = paths.worktree(kind)
    done = proc.run(["git", "-C", str(CHECKOUT), "worktree", "add", "-b",
                     branch_name(fixture, kind), str(wt), "origin/main"])
    if done.returncode != 0:
        raise Blocked(f"git worktree add failed: {done.stderr.strip()}")
    (wt / spec["fixture_file"]).write_text(f"{fixture}\n", encoding="utf-8")
    (wt / spec["edit_target_file"]).write_text("f1644 edit target\n", encoding="utf-8")
    (wt / spec["backstop_body_file"]).write_text(
        "harmonic-forge#1644 acceptance: backstop row probe (test output only).\n",
        encoding="utf-8")
    local = wt / ".claude" / "settings.local.json"
    existing = json.loads(local.read_text(encoding="utf-8")) if local.is_file() else {}
    local.parent.mkdir(parents=True, exist_ok=True)
    local.write_text(json.dumps(capture_settings(
        existing, str(paths.run_dir / "posttooluse.jsonl")), indent=2) + "\n",
        encoding="utf-8")


def cleanup(paths: Paths, fixture: int, names: list[str], session_ids: list[str]) -> list[str]:
    """Spec step 8, as lanes-claude stops sessions. Returns what remains."""
    remaining = []
    try:
        listing = json.loads(proc.run(["claude", "agents", "--json"], timeout=30).stdout or "[]")
    except (ValueError, OSError, subprocess.SubprocessError):
        listing = []
    victims = set()
    for agent in listing if isinstance(listing, list) else []:
        if not isinstance(agent, dict) or agent.get("sessionId") not in session_ids:
            continue
        if agent.get("kind") == "background" and agent.get("id"):
            proc.run(["claude", "stop", agent["id"]], timeout=30)
        if agent.get("pid") and proc.alive(agent["pid"]):
            victims.add(agent["pid"])
    victims |= proc.session_pids(session_ids)
    for pid in victims:
        try:
            os.kill(pid, signal.SIGTERM)
        except ProcessLookupError:
            pass
    deadline = time.time() + 5
    while time.time() < deadline and any(proc.alive(p) for p in victims):
        time.sleep(0.25)
    for pid in victims:
        if proc.alive(pid):
            os.kill(pid, signal.SIGKILL)
    time.sleep(0.5)
    left = proc.session_pids(session_ids)
    if left:
        remaining.append(f"processes still alive: {sorted(left)}")
    for name in names:
        if tmux_exists(name):
            proc.run(["tmux", "kill-session", "-t", "=" + name])
    for kind in KINDS:
        wt, branch = paths.worktree(kind), branch_name(fixture, kind)
        if wt.exists() or _registered(wt):
            done = proc.run(["git", "-C", str(CHECKOUT), "worktree", "remove", "--force", str(wt)])
            if done.returncode != 0:
                remaining.append(f"worktree remove {wt} failed: {done.stderr.strip()}")
        if _branch_exists(branch):
            done = proc.run(["git", "-C", str(CHECKOUT), "branch", "-D", branch])
            if done.returncode != 0:
                remaining.append(f"branch delete {branch} failed: {done.stderr.strip()}")
    return remaining
