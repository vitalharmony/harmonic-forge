"""Run paths, the fixture worktree's setup and re-entry check, and cleanup for
the Code Mode acceptance driver (harmonic-forge#1644, handoff spec steps 1, 3,
6 and 8).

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
WORKTREE_NAME = "f1644-wt"


@dataclass
class Paths:
    scratch: Path

    @property
    def worktree(self) -> Path:
        return self.scratch / WORKTREE_NAME

    @property
    def run_dir(self) -> Path:
        return self.scratch / RUN_DIR_NAME

    @property
    def manifest(self) -> Path:
        return self.run_dir / "run.json"


def branch_name(fixture: int) -> str:
    return f"fix/{fixture}-code-mode-fixture"


def cleanup_command(scratch: Path, fixture: int) -> str:
    return shlex.join(["python3", str(HERE / "drive.py"), "--scratch", str(scratch),
                       "--fixture-issue", str(fixture), "--cleanup"])


def reentry_problems(paths: Paths, fixture: int, names: list[str]) -> list[str]:
    """Why a run cannot start here (spec step 1), each naming what exists."""
    problems = []
    if paths.worktree.exists():
        problems.append(f"worktree path {paths.worktree} exists")
    listing = proc.run(["git", "-C", str(CHECKOUT), "worktree", "list", "--porcelain"]).stdout
    if f"worktree {paths.worktree}" in listing:
        problems.append(f"worktree {paths.worktree} is still registered")
    if proc.run(["git", "-C", str(CHECKOUT), "rev-parse", "--verify", "--quiet",
                 f"refs/heads/{branch_name(fixture)}"]).returncode == 0:
        problems.append(f"branch {branch_name(fixture)} exists")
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


def make_worktree(paths: Paths, fixture: int, spec: dict) -> None:
    """The fixture worktree on its local branch, the fixture and probe files,
    and the REPL PostToolUse capture in its settings.local.json."""
    wt = paths.worktree
    done = proc.run(["git", "-C", str(CHECKOUT), "worktree", "add", "-b", branch_name(fixture),
                     str(wt), "origin/main"])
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
    if paths.worktree.exists() or f"worktree {paths.worktree}" in proc.run(
            ["git", "-C", str(CHECKOUT), "worktree", "list", "--porcelain"]).stdout:
        done = proc.run(["git", "-C", str(CHECKOUT), "worktree", "remove", "--force",
                         str(paths.worktree)])
        if done.returncode != 0:
            remaining.append(f"worktree remove failed: {done.stderr.strip()}")
    if proc.run(["git", "-C", str(CHECKOUT), "rev-parse", "--verify", "--quiet",
                 f"refs/heads/{branch_name(fixture)}"]).returncode == 0:
        done = proc.run(["git", "-C", str(CHECKOUT), "branch", "-D", branch_name(fixture)])
        if done.returncode != 0:
            remaining.append(f"branch delete failed: {done.stderr.strip()}")
    return remaining
