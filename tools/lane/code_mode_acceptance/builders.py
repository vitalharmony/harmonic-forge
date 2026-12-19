"""Settings, argv, env and row builders for the Code Mode acceptance driver
(harmonic-forge#1644, handoff spec step 2). Unit-tested without tmux; the only
side effects are the launcher's own read-only calls (`lane_hookset.py root` /
`build`, `manifest_slots launch`)."""
from __future__ import annotations

import hashlib
import json
import os
import re
import shlex
import subprocess
import uuid
from dataclasses import dataclass, field
from pathlib import Path

import proc
import table

HERE = Path(__file__).resolve().parent
LANE_DIR = HERE.parent
CHECKOUT = LANE_DIR.parent.parent

DEFAULT_MODEL = "claude-haiku-5-5"
DEFAULT_SWITCH_MODEL = "claude-sonnet-5-5"
SESSION_TIMEOUT = 3600
MARKER = "[f1644-row:{row}] "
#: The groups whose sessions work on the deep fixture branch (operator ruling
#: 1, issuecomment-7876019482): model_tier_gate refuses every haiku call on a
#: deep branch, so every other group works on the standard-tier branch.
DEEP_GROUPS = ("model_tier", "backstop")

# The manifest_slots call `_gh_config_dir.sh` makes, as written there.
_GH_IDENTITY_CODE = (
    "import sys\n"
    "sys.path.insert(0, sys.argv[1] + '/tools/onboard')\n"
    "import manifest_slots\n"
    "sys.exit(manifest_slots.main(['launch', *sys.argv[2:]]))\n"
)

# The PostToolUse capture hook body: one JSON line per REPL payload.
_CAPTURE_CODE = ("import json,sys\n"
                 "payload=json.load(sys.stdin)\n"
                 "open(sys.argv[1],'a',encoding='utf-8').write(json.dumps(payload)+'\\n')\n")


class Blocked(Exception):
    """The run cannot proceed for a reason outside Code Mode."""


def load_rows(path: Path = table.ROWS_PATH) -> list[dict]:
    """The rows, in `order`."""
    return table.load_rows(path)


@dataclass
class Session:
    mode: str
    group: str
    rows: list[dict]
    session_id: str = field(default_factory=lambda: str(uuid.uuid4()))
    permission_mode: str | None = None
    fixture: str = "standard"   # which worktree: "deep" or "standard"

    @property
    def name(self) -> str:
        return f"f1644-{self.mode}-{self.group}"


def plan_sessions(rows: list[dict], modes: list[str]) -> list[Session]:
    """One session per (mode, group) in row order, each group's rows sorted by
    `order`. A ruled-UNRUN row and a row not judged in a mode are not sent.
    A `DEEP_GROUPS` session works in the deep worktree, every other in the
    standard one."""
    sessions: dict[tuple[str, str], Session] = {}
    for mode in modes:
        for row in sorted(rows, key=lambda r: r["order"]):
            if row.get("status") == "ruled_unrun" or mode not in row.get("modes", []):
                continue
            key = (mode, row["session"])
            if key not in sessions:
                sessions[key] = Session(mode, row["session"], [], fixture=(
                    "deep" if row["session"] in DEEP_GROUPS else "standard"))
            sessions[key].rows.append(row)
            if row.get("permission_mode"):
                sessions[key].permission_mode = row["permission_mode"]
    return list(sessions.values())


def row_steps(row: dict, fixture_key: str, switch_model: str) -> list[dict]:
    """A row's steps with placeholders filled and the marker on each prompt.
    A `model` step names the model the driver picks in the `/model` picker."""
    raw = row.get("steps") or [{"kind": "prompt", "text": row["prompt"]}]
    steps = []
    for step in raw:
        step = dict(step)
        for key in ("text", "model"):
            if key in step:
                step[key] = step[key].replace("{fixture_key}", fixture_key).replace(
                    "{switch_model}", switch_model)
        if "text" in step and step["kind"] == "prompt":
            step["text"] = MARKER.format(row=row["id"]) + step["text"]
        steps.append(step)
    return steps


def root_fields(lane_dir: Path = LANE_DIR) -> list[str]:
    """`lane_hookset.py root` exactly as `_lane_forge_root.sh:20` calls it:
    set, root, source, as-written."""
    done = subprocess.run(
        ["python3", "-I", "-E", f"{lane_dir}/lane_hookset.py", "root",
         "--launcher-checkout", f"{lane_dir}/../.."],
        capture_output=True, text=True, check=False)
    fields = done.stdout.split("\0")
    if done.returncode != 0 or len(fields) != 5 or fields[4] != "" or not all(fields[:4]):
        raise Blocked(f"lane_hookset.py root failed (exit {done.returncode}): {done.stderr.strip()}")
    return fields[:4]


def build_settings(lane_dir: Path = LANE_DIR) -> str:
    """The `--settings` value, from `lane_hookset.py build` called with the
    root fields as `_cli_launch.sh:745-758` calls it (Lane 2: no policy)."""
    view_set, forge_root, source, written = root_fields(lane_dir)
    done = subprocess.run(
        ["python3", "-I", "-E", f"{lane_dir}/lane_hookset.py", "build", "--set", view_set,
         "--forge-root", forge_root, "--forge-root-source", source,
         "--forge-root-as-written", written],
        capture_output=True, text=True, check=False)
    value = done.stdout.rstrip("\n")
    if done.returncode != 0 or not value:
        raise Blocked(f"lane_hookset.py build failed (exit {done.returncode}): {done.stderr.strip()}")
    return value


def build_argv(settings: str, session_id: str, name: str, model: str = DEFAULT_MODEL,
               permission_mode: str | None = None) -> list[str]:
    """The claude argv (spec step 2). No --plugin-dir: the Q3 deviation."""
    argv = ["claude", "--model", model, "--session-id", session_id, "--settings", settings,
            "--name", name]
    if permission_mode:
        argv += ["--permission-mode", permission_mode]
    return argv


def build_env(base: dict[str, str], gh_config_dir: str, code_mode: bool) -> dict[str, str]:
    """The `env -i` profile (spec step 2). `base` is the driver's own environ;
    only HOME, PATH, LANG and, when set, GH_ACCT_HOME and CLAUDE_CODE_TMPDIR
    pass through. GH_TOKEN is never set."""
    env = {
        "HOME": base.get("HOME", ""),
        "PATH": base.get("PATH", ""),
        "TERM": "xterm-256color",
        "LANG": base.get("LANG", "C.UTF-8"),
        "LANE": "2",
        "LANE_AGENT": "claude",
        "GH_CONFIG_DIR": gh_config_dir,
        "CLAUDE_CODE_ENABLE_PROMPT_SUGGESTION": "false",
    }
    for name in ("GH_ACCT_HOME", "CLAUDE_CODE_TMPDIR"):
        if base.get(name):
            env[name] = base[name]
    if code_mode:
        env["CLAUDE_CODE_EXPERIMENTAL_CODE_MODE"] = "1"
    return env


def build_tmux_argv(name: str, cwd: str, env: dict[str, str], argv: list[str],
                    timeout: int = SESSION_TIMEOUT) -> list[str]:
    """`tmux new-session -d -- env -i ... timeout --foreground N <argv>`."""
    return (["tmux", "new-session", "-d", "-s", name, "-x", "200", "-y", "50", "-c", cwd, "--",
             "env", "-i", *[f"{k}={v}" for k, v in env.items()],
             "timeout", "--foreground", str(timeout), *argv])


def transcript_path(home: str, cwd: str, session_id: str) -> Path:
    """`~/.claude/projects/<cwd slug>/<session-id>.jsonl`: every character
    outside [A-Za-z0-9] in the cwd becomes `-`."""
    slug = re.sub(r"[^A-Za-z0-9]", "-", cwd)
    return Path(home) / ".claude" / "projects" / slug / f"{session_id}.jsonl"


def capture_settings(existing: dict, capture_file: str) -> dict:
    """The worktree's settings.local.json with the REPL PostToolUse capture added."""
    settings = json.loads(json.dumps(existing))
    command = shlex.join(["python3", "-I", "-c", _CAPTURE_CODE, capture_file])
    hooks = settings.setdefault("hooks", {}).setdefault("PostToolUse", [])
    hooks.append({"matcher": "REPL", "hooks": [{"type": "command", "command": command}]})
    return settings


def gh_identity(origin: str, target: Path, lane: str = "2") -> tuple[str, str, str]:
    """`(mode, account, slot)` from `manifest_slots launch`, run as
    `_gh_config_dir.sh` runs it. Only a `lane` or `slot` identity is used."""
    env = {k: v for k, v in os.environ.items() if k != "FORGE_PROJECTS_MANIFEST"}
    done = proc.run(["python3", "-I", "-c", _GH_IDENTITY_CODE, str(CHECKOUT), origin, str(target),
                     lane], env=env)
    lines = done.stdout.splitlines() + ["", "", "", ""]
    mode, account, slot = lines[0], lines[1], lines[2]
    if done.returncode != 0 or not account:
        raise Blocked(f"manifest_slots launch refused {origin}: {done.stderr.strip()}")
    if mode not in ("lane", "slot") or not slot:
        raise Blocked(f"gh identity mode {mode!r} names no slot; the launcher's GH_CONFIG_DIR "
                      "cannot be reproduced")
    return mode, account, slot


def run_manifest(args: object, worktrees: dict[str, tuple[Path, str]], forge_root: str,
                 source: str, identity: tuple[str, str, str], settings: str) -> dict:
    """The run's `run.json` before any session: the profile every session
    shares. `worktrees` maps "deep"/"standard" to `(path, branch)`."""
    gh_mode, account, slot = identity
    user_settings = Path.home() / ".claude" / "settings.json"
    try:
        default_mode = json.loads(user_settings.read_text())["permissions"]["defaultMode"]
    except (OSError, ValueError, KeyError, TypeError):
        default_mode = None
    return {
        "issue": "harmonic-forge#1644", "fixture_issue": args.fixture_issue,
        "model": args.model, "switch_model": args.switch_model,
        "worktrees": {kind: {"path": str(path), "branch": branch,
                             "head": proc.run(["git", "-C", str(path), "rev-parse",
                                               "HEAD"]).stdout.strip()}
                      for kind, (path, branch) in worktrees.items()},
        "forge_root": forge_root, "forge_root_source": source,
        "hook_commit_forge_root": proc.run(["git", "-C", forge_root, "rev-parse",
                                            "HEAD"]).stdout.strip(),
        "gh_identity": {"mode": gh_mode, "account": account, "slot": slot},
        "permission_mode_default": default_mode,
        "deviations": ["no LANE_ROUTE_MOD", "no --plugin-dir tools/routing/mod (operator Q3)"],
        "settings_sha256": hashlib.sha256(settings.encode()).hexdigest(),
        "sessions": [],
    }
