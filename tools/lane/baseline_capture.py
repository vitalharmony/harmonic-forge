#!/usr/bin/env python3
"""Capture the effective launch tuple of every lane x agent x argument-shape
cell, without starting a single agent session (harmonic-forge#322 AC8).

Why this exists
---------------
AC8 requires proving that "existing Claude and Codex invocations behave
identically" across the registry refactor. That is only falsifiable against an
artifact recorded BEFORE the refactor -- it cannot be reconstructed afterwards
from the refactored code, because the refactored code is the thing under
suspicion. So the pre-refactor tuples are captured here and committed as
`baseline_launch_tuples.json`, and the post-refactor run must reproduce every
Claude and Codex cell byte-for-byte.

What a "launch tuple" is (harmonic-forge#322 NC6)
-------------------------------------------------
Not just the flag list. A `GH_CONFIG_DIR` or cwd regression is exactly the
silent-and-total failure this issue exists to prevent, and would be invisible
in a flags-only diff. Each cell records:

  * `argv`     -- the full `systemd-inhibit ...` command line, which carries
                  the `--why` string (AC7) and the agent's own flags
  * `cwd`      -- the directory the launcher `cd`-ed into before exec
  * `env`      -- LANE, LANE_AGENT, GH_CONFIG_DIR as the child actually sees them

How it captures without launching
---------------------------------
The launchers end in `exec systemd-inhibit ... "${cli_args[@]}"`. A stub
`systemd-inhibit` placed first on PATH records its own argv/cwd/env as JSON and
exits 0, so the real agent CLI is never reached. Stub `claude`/`codex`
binaries answer `--version` for the registry's version floor (AC9) and nothing
else.

The tree it runs against is a disposable fixture, never a real lane worktree --
the launchers `cd` into `<project>-lane2`/`-lane3` by design, so a naive test
would start a session in the operator's actual Lane 2 tree. See the handoff's
Pre-Flight Preconditions.

The fixture's `origin` is a local bare repo reached through a `url.<local>.
insteadOf` rewrite of a `github.com/vitalharmony/...` URL, so that
`_gh_config_dir.sh` sees a vitalharmony remote (exercising GH_CONFIG_DIR) while
`git ls-remote origin` still resolves offline and deterministically.

Usage
-----
    python3 tools/lane/baseline_capture.py --lane-dir tools/lane
    python3 tools/lane/baseline_capture.py --lane-dir tools/lane --out fixture.json
    python3 tools/lane/baseline_capture.py --lane-dir <ref-checkout>/tools/lane \\
        --compare tools/lane/baseline_launch_tuples.json

`--compare` is the AC8 assertion: it diffs the captured tuples against a
committed fixture and exits non-zero on any Claude or Codex difference.
"""

from __future__ import annotations

import argparse
import json
import os
import pwd
import shutil
import subprocess
import sys
import tempfile
from pathlib import Path

# The per-user instance settings accessor (harmonic-forge#1505), by this file's
# own resolved location; appended, so nothing there shadows a lane module.
sys.path.append(str(Path(__file__).resolve().parent.parent / "settings"))
import instance  # noqa: E402
from fixture_forge_root import pin_forge_root  # noqa: E402,F401

LANES = ("1", "2", "3")
AGENTS = ("claude", "codex")

# The four argument shapes harmonic-forge#363 exercised. Named so a diff points
# at a shape rather than at an index.
ARG_SHAPES: dict[str, list[str]] = {
    "none": [],
    "quoted-with-spaces": ["-p", "two words here"],
    "glob": ["*.md"],
    "explicit-permission-mode": ["--permission-mode", "plan"],
}

# Only these two agents are covered by AC8's byte-identity claim.
AC8_AGENTS = ("claude", "codex")

CAPTURED_ENV_KEYS = ("LANE", "LANE_AGENT", "GH_CONFIG_DIR", "GH_TOKEN")

#: harmonic-forge#1531: the operator's values, written into each fixture's
#: instance.toml so a capture launches exactly as the frozen tuples recorded.
LANE3_POLICY = "/usr/local/share/hrse-gate/claude-lane3.json"
CODEX_HOOK_PATH = "~/Harmonic_Projects/HRSE2/.codex/hooks.json"

_STUB_INHIBIT = """#!/usr/bin/env python3
import json, os, sys
# harmonic-forge#1531: the launcher's no-op probe succeeds and is never recorded.
if os.environ.get("HF_INHIBIT_PROBE"):
    sys.exit(0)
payload = {
    "argv": ["systemd-inhibit"] + sys.argv[1:],
    "cwd": os.getcwd(),
    "env": {k: os.environ.get(k) for k in %(keys)r},
}
# Opt-in extra keys (harmonic-forge#756 asserts TMPDIR). Recorded OUTSIDE
# "env" and only when asked, so a baseline capture's cells are unchanged.
_extra = os.environ.get("LANE_CAPTURE_EXTRA_ENV", "")
if _extra:
    payload["extra_env"] = {k: os.environ.get(k) for k in _extra.split(",") if k}
with open(os.environ["LANE_CAPTURE_OUT"], "w") as fh:
    json.dump(payload, fh)
"""

_STUB_AGENT = """#!/usr/bin/env bash
# Stub %(name)s -- answers --version for the registry's floor check and
# nothing else. Never reached during capture: systemd-inhibit is stubbed too.
if [ "${1:-}" = "--version" ]; then
  echo "%(version)s"
  exit 0
fi
exit 0
"""

# Versions the stubs report. Above every floor the registry declares, so a
# capture run is never rejected by AC9's check -- the floor itself is tested
# separately, with deliberately-low stubs.
STUB_VERSIONS = {
    "claude": "2.1.353 (Claude Code)",
    "codex": "codex-cli 0.157.0",
}


class FixtureCommandError(subprocess.CalledProcessError):
    """A CalledProcessError whose message carries the command's stderr and
    stdout, decoded with errors="replace" (harmonic-forge#1549)."""

    def __str__(self) -> str:
        def text(data: bytes | str | None) -> str:
            if isinstance(data, bytes):
                data = data.decode("utf-8", errors="replace")
            return (data or "").strip()
        return (f"{super().__str__()}\nstderr: {text(self.stderr)}\n"
                f"stdout: {text(self.output)}")


def _run(args: list[str], cwd: Path | None = None) -> None:
    """Run a fixture setup command; a failure raises FixtureCommandError
    (harmonic-forge#1549: an intermittent exit 128 from `git worktree add` was
    undiagnosable because its stderr was captured and dropped)."""
    result = subprocess.run(args, cwd=cwd, capture_output=True)
    if result.returncode != 0:
        raise FixtureCommandError(result.returncode, args,
                                  output=result.stdout, stderr=result.stderr)


def write_codex_hooks(checkout: Path) -> None:
    """Register the three gates `_cli_launch.sh` requires before it will start
    a Codex lane (harmonic-forge#778), in the shape
    `verify_codex_registration.py` accepts, pointing at this checkout's real
    hook files."""
    tools = Path(__file__).resolve().parent.parent
    scripts = (tools / "hooks" / "block_missing_preclose_inspection.py",
               tools / "hooks" / "batch_gate.py",
               tools / "gh" / "block_closing_keywords.py")
    config = {"hooks": {"PreToolUse": [{"matcher": "^Bash$", "hooks": [
        {"type": "command", "command": f"python3 {script}"} for script in scripts
    ]}]}}
    hooks_json = checkout / ".codex" / "hooks.json"
    hooks_json.parent.mkdir(parents=True, exist_ok=True)
    hooks_json.write_text(json.dumps(config))


def link_forge_tools(home: Path, tools: Path) -> Path:
    """Make `<home>/harmonic-forge` a fixture forge root over the checkout under
    test's `tools/` and return it (harmonic-forge#1307, #1526): `tools/hooks` and `tools/gh` are
    copied, since a build refuses a target resolving outside the root (round 1),
    and every other child is linked. Never the checkout itself: the root's
    `sync_rules.py --pull` would run a real `git pull --ff-only` on it."""
    forge = home / "harmonic-forge"
    if not (forge / "tools").exists():
        (forge / "tools").mkdir(parents=True)
        for child in tools.resolve().iterdir():
            if child.name in ("hooks", "gh"):
                shutil.copytree(child, forge / "tools" / child.name, ignore=shutil.ignore_patterns("__pycache__"))
            else:
                (forge / "tools" / child.name).symlink_to(child)
    return forge


#: harmonic-forge#1396: the fixture lane tokens and the stub gh that knows them.
FIXTURE_LANE_TOKENS = {lane: f"fixture-lane{lane}-token" for lane in ("1", "2", "3")}

_STUB_GH = """#!/usr/bin/env bash
if [ "$*" = "api user --jq .login" ]; then
  case "${GH_TOKEN:-}" in fixture-lane[123]-token) echo vitalharmony; exit 0 ;; esac
  echo "gh stub: bad credentials" >&2; exit 1
fi
echo "gh stub: unexpected call: $*" >&2; exit 1
"""


def write_lane_slots(home: Path) -> None:
    """Each lane's `vitalharmony-lane<N>` slot as `projects_token.py migrate`
    leaves it: the fixture token in the bare `token` file (0600) and none in
    hosts.yml, which the launcher refuses (harmonic-forge#1396, #1577)."""
    for lane, token in FIXTURE_LANE_TOKENS.items():
        slot = home / ".config" / "gh-accounts" / f"vitalharmony-lane{lane}"
        slot.mkdir(parents=True, exist_ok=True)
        (slot / "hosts.yml").write_text("github.com:\n    git_protocol: https\n")
        bare = slot / "token"
        bare.write_text(f"{token}\n")
        bare.chmod(0o600)


def build_fixture_tree(
    root: Path,
    project: str = "proj",
    *,
    versions: dict[str, str] | None = None,
) -> tuple[Path, Path]:
    """Create a disposable <project>/<project>-lane2/<project>-lane3 tree.

    Returns (main_checkout, stub_bin). The tree's `origin` resolves offline.
    `versions` overrides what the stub agent CLIs report for `--version`, which
    is how AC9's floor is exercised from below without downgrading a real CLI.
    """
    versions = {**STUB_VERSIONS, **(versions or {})}
    # The bare repo's own path ends in `github.com/<owner>/<repo>.git` for a
    # repo projects.toml registers (harmonic-forge#1507: _gh_config_dir.sh
    # resolves the account through the manifest and refuses an unregistered
    # origin), so GH_CONFIG_DIR resolution is exercised by a remote URL that
    # is nonetheless a local path and never touches the network. Simpler and
    # more honest than a url.insteadOf rewrite -- `git remote get-url` applies
    # insteadOf, so a rewrite would have hidden the github-shaped URL from the
    # very check under test. The session label still resolves bare: it is
    # looked up by checkout PATH, and this tree's path is registered nowhere.
    origin = root / "github.com" / "vitalharmony" / "harmonic-forge.git"
    origin.parent.mkdir(parents=True)
    _run(["git", "init", "--bare", "-b", "main", str(origin)])

    main = root / project
    _run(["git", "init", "-b", "main", str(main)])
    _run(["git", "config", "user.email", "lane@example.invalid"], cwd=main)
    _run(["git", "config", "user.name", "Lane Fixture"], cwd=main)
    # harmonic-forge#1549: a commit or fetch can start background auto-gc /
    # maintenance, whose `worktree prune` removed the half-built
    # .git/worktrees/<name> mid `git worktree add` ("could not open
    # '.git/worktrees/proj-lane2/locked' for writing", 1/200 under load).
    _run(["git", "config", "gc.auto", "0"], cwd=main)
    _run(["git", "config", "maintenance.auto", "false"], cwd=main)
    (main / "README.md").write_text("fixture\n")
    _run(["git", "add", "README.md"], cwd=main)
    _run(["git", "commit", "-q", "-m", "fixture"], cwd=main)

    _run(["git", "remote", "add", "origin", str(origin)], cwd=main)
    _run(["git", "push", "-q", "origin", "main"], cwd=main)
    _run(["git", "fetch", "-q", "origin", "main"], cwd=main)

    for lane in ("2", "3"):
        _run(
            ["git", "worktree", "add", "-q", "--detach",
             str(root / f"{project}-lane{lane}"), "origin/main"],
            cwd=main,
        )

    stub_bin = root / "stubbin"
    stub_bin.mkdir()
    inhibit = stub_bin / "systemd-inhibit"
    inhibit.write_text(_STUB_INHIBIT % {"keys": list(CAPTURED_ENV_KEYS)})
    inhibit.chmod(0o755)
    for name, version in versions.items():
        for binary in (name, f"{name}-api", f"{name}-pro"):
            stub = stub_bin / binary
            stub.write_text(_STUB_AGENT % {"name": binary, "version": version})
            stub.chmod(0o755)

    # harmonic-forge#1396: the launchers probe each lane slot's token with
    # `gh api user --jq .login` before launching. This stub answers it for the
    # fixture tokens `write_lane_slots` stores, and fails for anything else, so
    # a launch on a missing or wrong token is refused exactly as live.
    gh = stub_bin / "gh"
    gh.write_text(_STUB_GH)
    gh.chmod(0o755)

    # `_cli_launch.sh` checks `$PWD` (each lane's checkout) and
    # `$HOME/Harmonic_Projects/HRSE2`; the caller owns HOME, so it writes that
    # one (see `capture_all`).
    for checkout in (main, root / f"{project}-lane2", root / f"{project}-lane3"):
        write_codex_hooks(checkout)

    return main, stub_bin


#: harmonic-forge#1529 (option A): a Codex Lane 2/3 launch refuses without a
#: projects_root, and `~/Harmonic_Projects` keeps the frozen launch tuples'
#: `<HOME>/Harmonic_Projects/...` add-dirs byte-identical.
_FIXTURE_PROJECTS_ROOT = "~/Harmonic_Projects"


def write_overlay_declaration(home: Path, value: str = "operator",
                              projects_root: str | None = _FIXTURE_PROJECTS_ROOT) -> Path:
    """Write `<home>/.config/harmonic-forge/instance.toml` declaring
    `lane_hook_overlay` (harmonic-forge#1525) and return its path.

    `projects_root` is declared as given; None omits it (harmonic-forge#1529:
    a launcher cell with no projects root, which must refuse).

    Every Claude launch now refuses without the declaration, so a fixture HOME
    holds one, and `capture_cell` pins XDG_CONFIG_HOME to `<home>/.config` so
    the launch reads it rather than the operator's. Refuses the real home
    directory: a fixture never writes the operator's settings.
    """
    real = Path(pwd.getpwuid(os.getuid()).pw_dir).resolve()
    if Path(home).resolve() == real:
        raise ValueError(f"refusing to write the lane hook overlay declaration under the real home {real}")
    path = instance.config_path({"XDG_CONFIG_HOME": str(Path(home) / ".config")})
    path.parent.mkdir(parents=True, exist_ok=True)
    # harmonic-forge#1531: the two launch inputs that moved from the registry to
    # instance.toml, declared as on the operator's machine so the frozen launch
    # tuples are reproduced byte-identical.
    text = (f'lane_hook_overlay = "{value}"\n'
            f'lane3_policy = "{LANE3_POLICY}"\n'
            f'codex_hook_paths = ["{CODEX_HOOK_PATH}"]\n')
    if projects_root is not None:
        text += f'projects_root = "{projects_root}"\n'
    path.write_text(text, encoding="utf-8")
    return path


def capture_cell(
    lane_dir: Path,
    main: Path,
    stub_bin: Path,
    lane: str,
    launch_args: list[str],
    *,
    env_overrides: dict[str, str] | None = None,
) -> dict:
    """Run one launcher and return its recorded launch tuple (or an error)."""
    with tempfile.TemporaryDirectory() as out_dir:
        out = Path(out_dir) / "capture.json"
        env = dict(os.environ)
        # Strip anything that would leak the operator's real session into the
        # capture, then rebuild a minimal deterministic environment.
        for key in ("LANE", "LANE_AGENT", "LANE_CLI", "LANE_PERMISSION_MODE",
                    "LANE_DEFAULT_MODEL", "LANE_DEFAULT_EFFORT",
                    "CLAUDE_CODE_EFFORT_LEVEL", "ANTHROPIC_MODEL",
                    "ANTHROPIC_DEFAULT_OPUS_MODEL", "ANTHROPIC_DEFAULT_SONNET_MODEL",
                    "ANTHROPIC_DEFAULT_FABLE_MODEL", "ANTHROPIC_DEFAULT_HAIKU_MODEL",
                    "GH_CONFIG_DIR", "GOOGLE_CLOUD_PROJECT",
                    # harmonic-forge#1014: never retitle the operator's pane.
                    "TMUX", "TMUX_PANE", "LANE_LABEL",
                    # harmonic-forge#1284 (folded, operator 2026-11-07): a
                    # Claude Code lane session exports this as `false`, so a
                    # capture run from one read the session's value back
                    # instead of what the launcher set.
                    "CLAUDE_CODE_ENABLE_PROMPT_SUGGESTION",
                    # harmonic-forge#1645: the launcher no longer sets it, so
                    # a caller's shell value is kept out of the capture, which
                    # then shows the launcher sets nothing.
                    "CLAUDE_CODE_EXPERIMENTAL_CODE_MODE",
                    # harmonic-forge#1655: a lane session exports its temp root.
                    "CLAUDE_CODE_TMPDIR",
                    # harmonic-forge#1307: each refuses every Claude launch.
                    "CLAUDE_CODE_SIMPLE", "CLAUDE_CODE_SAFE_MODE",
                    "CLAUDE_CODE_RESTRICTED", "CLAUDE_CODE_USE_COWORK_PLUGINS",
                    # Pinned to $HOME/.claude, and the capture's HOME differs.
                    "CLAUDE_CONFIG_DIR",
                    # harmonic-forge#1525/#1526: pinned below, so the overlay
                    # declaration and the forge root are the fixture's.
                    "XDG_CONFIG_HOME", "HARMONIC_FORGE_ROOT"):
            env.pop(key, None)
        env["PATH"] = f"{stub_bin}{os.pathsep}{env['PATH']}"
        env["LANE_CAPTURE_OUT"] = str(out)
        env["HOME"] = env.get("HOME", str(main))
        env.update(env_overrides or {})
        pin_forge_root(env, lane_dir)

        proc = subprocess.run(
            ["bash", str(lane_dir / f"lane{lane}"), *launch_args],
            cwd=main,
            env=env,
            capture_output=True,
            text=True,
        )
        if not out.exists():
            return {
                "launched": False,
                "returncode": proc.returncode,
                "stderr": proc.stderr.strip(),
            }
        payload = json.loads(out.read_text())
        payload["launched"] = True
        payload["returncode"] = proc.returncode
        payload["stderr"] = proc.stderr.strip()
        return payload


LANE_SETTINGS = "<LANE_SETTINGS>"


def _is_json_object(value: str) -> bool:
    try:
        return isinstance(json.loads(value), dict)
    except ValueError:
        return False


def _normalize(cell: dict, root: Path, lane_dir: Path,
               home: Path | None = None) -> dict:
    """Replace fixture-specific absolute paths with stable placeholders.

    Without this the fixture would record a `/tmp/xxxx` that differs on every
    run, and the AC8 diff would be pure noise.

    harmonic-forge#1307: the inline JSON object after `--settings` (the Forge
    lane hook set, merged with the Lane 3 policy where installed) becomes
    `<LANE_SETTINGS>`. Its content is asserted by the LaneHookSet tests, not
    frozen into twelve cells.
    """
    home = str(home) if home else os.environ.get("HOME", "")
    argv = cell.get("argv") if isinstance(cell, dict) else None
    if isinstance(argv, list):
        argv = list(argv)
        for i in range(1, len(argv)):
            if argv[i - 1] == "--settings" and _is_json_object(argv[i]):
                argv[i] = LANE_SETTINGS
        cell = {**cell, "argv": argv}

    def sub(value):
        if isinstance(value, str):
            value = value.replace(str(lane_dir), "<LANEDIR>")
            # GH_CONFIG_DIR is $HOME-derived; leaving the operator's real home
            # in a committed fixture would make it unusable on any other machine.
            # Before <ROOT>: `capture_all`'s fixture home lives under root.
            if home:
                value = value.replace(home, "<HOME>")
            return value.replace(str(root), "<ROOT>")
        if isinstance(value, list):
            return [sub(v) for v in value]
        if isinstance(value, dict):
            return {k: sub(v) for k, v in value.items()}
        return value

    return sub(cell)


def capture_all(lane_dir: Path) -> dict:
    """Capture every lane x agent x argument-shape cell."""
    cells: dict[str, dict] = {}
    with tempfile.TemporaryDirectory() as tmp:
        root = Path(tmp).resolve()
        main, stub_bin = build_fixture_tree(root)
        # A fixture HOME, never the operator's: the Codex hook-registration
        # guard reads $HOME/Harmonic_Projects/HRSE2, and the real one made
        # this pass locally while failing on CI (harmonic-forge#783).
        home = root / "home"
        write_codex_hooks(home / "Harmonic_Projects" / "HRSE2")
        write_lane_slots(home)
        forge = link_forge_tools(home, lane_dir.parent)
        write_overlay_declaration(home)
        for lane in LANES:
            for agent in AGENTS:
                for shape, args in ARG_SHAPES.items():
                    key = f"lane{lane}/{agent}/{shape}"
                    cell = capture_cell(
                        lane_dir, main, stub_bin, lane, args,
                        env_overrides={"LANE_CLI": agent, "HOME": str(home), "HARMONIC_FORGE_ROOT": str(forge)},
                    )
                    cells[key] = _normalize(cell, root, lane_dir, home)
    return {"schema": 1, "cells": cells}


# ---------------------------------------------------------------------------
# The two declared deltas -- everything AC8's "identically" is allowed to miss.
#
# AC8 says "existing Claude and Codex invocations behave identically." Two
# acceptance criteria of the SAME issue mandate a change to the launch tuple, so
# read literally AC8 contradicts AC2 and AC7. Lane 1's Plan-First verdict
# resolved that as "identical except for deliberately-specified, ENUMERATED
# additions" -- and required the enumeration to be committed rather than left as
# a soft reading. This is that enumeration for the tuple itself;
# `lane3_safety_additions.txt` is its companion for Lane 3 launch flags.
#
# Nothing outside these two is tolerated. The comparison below applies them to
# the BASELINE and then demands byte-identity, so a third change -- however
# well-intentioned -- fails the check until someone amends this list in its own
# issue.
#
#   1. AC2 -- LANE_AGENT is exported. It did not exist anywhere in the repo
#      before this issue (ADR-007 contract item 1 requires it alongside LANE),
#      so every baseline cell records it as null.
#   2. AC7 -- the systemd-inhibit --why string names the actual agent. Every
#      baseline cell says "Claude Code" regardless of what is being launched.
#   3. harmonic-forge#1014 -- a Claude lane carries its session name,
#      `--name lane<N>`, just before the caller's own arguments. The capture
#      repo is registered in no projects.toml, so the label is the bare lane.
#      Declared here, never re-captured into the fixture.
#   4. harmonic-forge#1250 -- a Claude lane loads the route-floor mod, just
#      before that session name. Declared the same way.
#   5. harmonic-forge#1396 -- a lane's GH_CONFIG_DIR is its own least-privilege
#      slot, `vitalharmony-lane<N>`, never the shared `vitalharmony` slot. The
#      lane is the cell's own captured LANE, so every call site applies it alike.
#
#   Not a delta: harmonic-forge#1307's `--settings <LANE_SETTINGS>` (the Forge
#   lane hook set, at step 4's argv position) was written INTO the fixture's
#   twelve Claude cells, each checked against a capture, and its JSON value is
#   normalized by `_normalize`. The Codex cells did not change.
#   harmonic-forge#1325's per-lane model and `--effort medium` were written
#   into the same twelve cells the same way.
# ---------------------------------------------------------------------------
DECLARED_DELTAS = ("AC2:LANE_AGENT-exported", "AC7:agent-aware-why",
                   "F1014:session-name", "F1250:route-floor-mod", "F1396:lane-slot")

# Operator-facing display name per agent, mirroring AGENT_DISPLAY in
# _agent_registry.sh. Duplicated here deliberately and minimally: the point of
# the check is to assert the shell's output independently, so reading the value
# out of the file under test would make the assertion circular.
AGENT_DISPLAY = {"claude": "Claude Code", "codex": "Codex"}


def _load_lane3_additions(path: Path) -> list[str]:
    """Read the Lane 3 safety-addition closed list (required change 9)."""
    if not path.exists():
        return []
    tokens = []
    for line in path.read_text().splitlines():
        line = line.split("#", 1)[0].strip()
        if line:
            tokens.append(line)
    return tokens


def _apply_declared_deltas(cell: dict, agent: str, key: str | None = None) -> dict:
    """Rewrite a baseline cell to carry the declared deltas.

    `key` (`lane<N>/<agent>/<shape>`) enables F1014's session name and F1250's mod,
    which need the lane and the argument shape; without it only AC2 and AC7 apply.
    """
    updated = json.loads(json.dumps(cell))
    if not updated.get("launched"):
        return updated
    updated["env"]["LANE_AGENT"] = agent
    lane_env = updated["env"].get("LANE")
    if lane_env in ("1", "2", "3") and \
            updated["env"].get("GH_CONFIG_DIR") == "<HOME>/.config/gh-accounts/vitalharmony":
        updated["env"]["GH_CONFIG_DIR"] = f"<HOME>/.config/gh-accounts/vitalharmony-lane{lane_env}"
    # harmonic-forge#1577 AC1: the lane token no longer reaches the agent (it did
    # as GH_TOKEN under #1396); the session carries GH_CONFIG_DIR alone, so
    # GH_TOKEN is null. The fixture predates GH_TOKEN as a captured key, so the
    # key is written here, explicitly unset, rather than left absent.
    if lane_env in ("1", "2", "3"):
        updated["env"]["GH_TOKEN"] = None
    updated["argv"] = [
        arg.replace("Claude Code", AGENT_DISPLAY[agent])
        if arg.startswith("--why=") else arg
        for arg in updated["argv"]
    ]
    if key is not None and agent == "claude":
        lane, _, shape = key.split("/")
        argv = updated["argv"]
        at = len(argv) - len(ARG_SHAPES[shape])
        updated["argv"] = (argv[:at] + ["--plugin-dir", "<LANEDIR>/../routing/mod", "--name", lane]
                           + argv[at:])
    return updated


def _only_listed_additions(actual: list[str], expected: list[str],
                           allowed: set[str]) -> bool:
    """True when `expected` is an in-order subsequence of `actual` and every
    token of `actual` outside that subsequence is in `allowed`."""
    from functools import lru_cache

    @lru_cache(maxsize=None)
    def fits(i: int, j: int) -> bool:
        if i == len(actual):
            return j == len(expected)
        if j < len(expected) and actual[i] == expected[j] and fits(i + 1, j + 1):
            return True
        return actual[i] in allowed and fits(i + 1, j)

    return fits(0, 0)


def compare(captured: dict, fixture: dict, lane3_additions: list[str]) -> list[str]:
    """Return AC8 differences.

    A Claude or Codex cell must equal its baseline exactly, once the two
    declared deltas above are applied. At Lane 3, a token from the committed
    safety-addition list may additionally appear -- today that list is empty, so
    Lane 3 must be exactly identical, which is the point.
    """
    diffs: list[str] = []
    got, want = captured["cells"], fixture["cells"]
    for key in sorted(set(got) | set(want)):
        agent = key.split("/")[1]
        if agent not in AC8_AGENTS:
            continue
        if key not in got:
            diffs.append(f"{key}: missing from capture")
            continue
        if key not in want:
            diffs.append(f"{key}: not present in baseline fixture")
            continue
        expected = _apply_declared_deltas(want[key], agent, key)
        actual = got[key]
        # `stderr` is not part of the documented launch tuple (argv/cwd/env,
        # see this module's own docstring) -- it leaks into the cell dict as
        # a byproduct of capture, not as an AC8 identity claim. harmonic-
        # forge#651 gives every launch a real stderr line (the platform-rules
        # sync, best-effort and non-deterministic in content -- it depends on
        # the operator's actual ~/harmonic-forge state), so it is excluded
        # from the comparison here rather than frozen into the fixture.
        expected = {k: v for k, v in expected.items() if k != "stderr"}
        actual = {k: v for k, v in actual.items() if k != "stderr"}
        if actual == expected:
            continue
        # A Lane 3 cell may differ by tokens on the committed closed list, and
        # by nothing else.
        #
        # harmonic-forge#756: "differ by" means ADDED tokens only -- the
        # baseline argv must survive as an in-order subsequence of the
        # captured one, and every extra token must be on the list. The old
        # check stripped listed tokens from the captured argv alone, which
        # only worked while no listed token was already in the baseline: once
        # `--add-dir`/`--sandbox`/`--no-daemon` were (harmonic-forge#644/#754),
        # stripping them removed the baseline's own copies too. Stripping from
        # both sides instead would let a listed safety flag silently DISAPPEAR,
        # which is the regression this gate exists to catch.
        if key.startswith("lane3/") and lane3_additions:
            rest_actual = {k: v for k, v in actual.items() if k != "argv"}
            rest_expected = {k: v for k, v in expected.items() if k != "argv"}
            if rest_actual == rest_expected and _only_listed_additions(
                    actual.get("argv", []), expected.get("argv", []),
                    set(lane3_additions)):
                continue
        diffs.append(
            f"{key}:\n    expected: {json.dumps(expected, sort_keys=True)}"
            f"\n    captured: {json.dumps(actual, sort_keys=True)}"
        )
    return diffs


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--lane-dir", type=Path,
                        default=Path(__file__).resolve().parent,
                        help="directory holding lane1/lane2/lane3 to capture")
    parser.add_argument("--out", type=Path,
                        help="write the captured tuples here as JSON")
    parser.add_argument("--compare", type=Path,
                        help="diff the capture against this committed fixture "
                             "and exit non-zero on any Claude/Codex change")
    args = parser.parse_args()

    if shutil.which("git") is None:
        print("baseline_capture: git not found", file=sys.stderr)
        return 2

    captured = capture_all(args.lane_dir.resolve())

    if args.out:
        args.out.write_text(json.dumps(captured, indent=2, sort_keys=True) + "\n")
        print(f"[baseline] wrote {len(captured['cells'])} cells to {args.out}")

    if args.compare:
        fixture = json.loads(args.compare.read_text())
        additions = _load_lane3_additions(
            args.compare.parent / "lane3_safety_additions.txt")
        diffs = compare(captured, fixture, additions)
        if diffs:
            print("[baseline] AC8 REGRESSION -- Claude/Codex launch tuples "
                  "changed beyond the declared deltas "
                  f"({', '.join(DECLARED_DELTAS)}):", file=sys.stderr)
            for diff in diffs:
                print(f"  {diff}", file=sys.stderr)
            return 1
        print("[baseline] AC8 holds: every Claude and Codex cell matches the "
              "committed baseline, differing only by the declared deltas "
              f"({', '.join(DECLARED_DELTAS)})")
        print(f"[baseline] Lane 3 safety additions permitted: "
              f"{additions or '(none — the list is empty)'}")

    if not args.out and not args.compare:
        print(json.dumps(captured, indent=2, sort_keys=True))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
