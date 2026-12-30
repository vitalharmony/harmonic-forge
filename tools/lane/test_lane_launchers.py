#!/usr/bin/env python3
"""Tests for the lane launchers and the closed agent registry (harmonic-forge#322).

Every test invokes the launcher scripts DIRECTLY with a controlled environment
and a disposable fixture tree. None of them starts a real session, and none runs
from a real lane worktree -- both are hard requirements, not conveniences:

  * The handoff's Lane 3 Gate Variant note: "the artifact under test is the
    thing that launches the gate session." Lane 3 cannot verify these launchers
    by using them, because a broken `lane3` prevents its own gate from starting.
  * The handoff's Pre-Flight Preconditions: the launchers `cd` into real lane
    worktrees by design, so a naive test starts a session in `<project>-lane2`.

`systemd-inhibit` is stubbed, so the recorded argv IS the effective launch
command and nothing is ever execed. See baseline_capture.py, which owns the
fixture builder these tests reuse.

Test-case numbering below follows the handoff's own "Test Cases (for Lane 3)"
list, so a Lane 3 gate can map each of its ten cases onto a named test.
"""

from __future__ import annotations

import json
import os
import shutil
import signal
import subprocess
import sys
import tempfile
import time
import unittest
import unittest.mock
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
import hookset_root  # noqa: E402
import lane_hookset  # noqa: E402
from _lane3_policy import lane3_policy_untrusted, needs_trusted_lane3_policy  # noqa: E402

import baseline_capture as bc  # noqa: E402

LANE_DIR = Path(__file__).resolve().parent
BASELINE = LANE_DIR / "baseline_launch_tuples.json"
ADDITIONS = LANE_DIR / "lane3_safety_additions.txt"


def _drift_lane3_env(tree) -> None:
    """A gate-worktree backend/.env that has drifted: a symlink to some other
    file. A real, non-symlink file there is refused, never relinked
    (harmonic-forge#875 sticky-wicket), so drift is modeled as a symlink."""
    stale = tree.root / "stale.env"
    stale.write_text("KEY=stale\n")
    (tree.lane3 / "backend").mkdir(exist_ok=True)
    (tree.lane3 / "backend" / ".env").symlink_to(stale)


def _place_route_mod(lane_dir: Path) -> None:
    """A copied lane dir resolves `../routing/mod` beside itself (harmonic-forge#1250)."""
    manifest = lane_dir.parent / "routing" / "mod" / ".claude-plugin" / "plugin.json"
    manifest.parent.mkdir(parents=True, exist_ok=True)
    manifest.write_text("{}\n")


def _place_hook_set(lane_dir: Path) -> None:
    """A copied lane dir carries the Forge lane hook set (harmonic-forge#1307).
    The builder is linked, not copied: it imports `hookset_root.py` and
    `../settings/instance.py` by its own resolved path (the real checkout). The
    operator overlay is copied beside it: the fixture HOME declares
    `"operator"`, which reads it from the set's own directory (harmonic-forge#1525)."""
    (lane_dir / "lane_hooks.json").write_text((LANE_DIR / "lane_hooks.json").read_text())
    (lane_dir / "lane_hooks.operator.json").write_text(
        (LANE_DIR / "lane_hooks.operator.json").read_text())
    (lane_dir / "lane_hookset.py").symlink_to(LANE_DIR / "lane_hookset.py")


def _lane_dir_in_forge(root: Path) -> Path:
    """An empty lane dir inside a minimal fixture forge root (harmonic-forge#1507).
    _gh_config_dir.sh resolves the origin's account through the projects.toml
    two levels above its own directory, so a copied lane dir needs tools/onboard
    beside it and a manifest registering the fixture origin -- at a path that
    is not the fixture checkout, so the session label stays bare."""
    forge = root / "lanedir-forge"
    lane_dir = forge / "tools" / "lane"
    lane_dir.mkdir(parents=True)
    for copied in ("onboard", "hooks", "gh"):  # hooks: every target resolves under the root (#1526)
        shutil.copytree(LANE_DIR.parent / copied, forge / "tools" / copied, ignore=shutil.ignore_patterns("__pycache__"))
    for sibling in LANE_DIR.parent.iterdir():
        # routing is never linked: _place_route_mod writes the mod at
        # lane_dir/../routing, and a link would write through into the checkout.
        if sibling.is_dir() and sibling.name not in ("lane", "onboard", "hooks", "gh", "routing"):
            (forge / "tools" / sibling.name).symlink_to(sibling)
    (forge / "projects.toml").write_text(
        "[[project]]\n"
        'name = "origin-fixture"\nprefix = "Q"\nrepo = "vitalharmony/harmonic-forge"\n'
        f'account = "vitalharmony"\npath = "{root / "unregistered-path"}"\n'
        'onboarded = false\nworkspace = "vh"\n'
        # harmonic-forge#1528: lane slots are a declared per-account mode.
        "\n[accounts.vitalharmony]\nlane_slots = true\n")
    return lane_dir


class _FixtureTree:
    """A disposable project tree with stubbed CLIs, as a context manager."""

    def __init__(self, *, versions: dict[str, str] | None = None,
                 with_backend_env: bool = False):
        self._versions = versions
        self._with_backend_env = with_backend_env

    def __enter__(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.root = Path(self._tmp.name).resolve()
        self.main, self.stub_bin = bc.build_fixture_tree(
            self.root, versions=self._versions)
        self.home = self.root / "home"
        # build_fixture_tree registers the Codex gates in each lane checkout;
        # this tree's HOME differs from capture_cell's default, so HRSE2's
        # copy is written here too.
        bc.write_codex_hooks(self.home / "Harmonic_Projects" / "HRSE2")
        # harmonic-forge#1396: each lane launches on its own slot's token.
        bc.write_lane_slots(self.home)
        # harmonic-forge#1307 change 3: the lane hook set's scripts resolve.
        self.forge = bc.link_forge_tools(self.home, LANE_DIR.parent)
        # harmonic-forge#1525: every Claude launch reads this declaration
        # (XDG_CONFIG_HOME is pinned to $HOME/.config by run and run_script).
        self.instance_toml = bc.write_overlay_declaration(self.home)
        self.lane2 = self.root / "proj-lane2"
        self.lane3 = self.root / "proj-lane3"
        self.lane_dir = LANE_DIR
        if self._with_backend_env:
            (self.main / "backend").mkdir()
            (self.main / "backend" / ".env").write_text("KEY=value\n")
            # harmonic-forge#875: the backend/.env step now looks the project
            # up in projects.toml first -- and only in the projects.toml of
            # the forge checkout the launcher itself lives in (preclose
            # survivor 4: FORGE_PROJECTS_MANIFEST is not honored there). So
            # every such fixture runs the launcher from its OWN fixture forge
            # root: real copies of tools/lane and tools/onboard (copies, since
            # both resolve their forge root through `readlink -f` /
            # `Path.resolve()`), the other tools/ siblings symlinked, and a
            # fixture projects.toml declaring no `lane3_env_task`. Never the
            # real manifest. A stub `mise` that knows only the tasks a test
            # defines means a test reaching the relink path cannot silently
            # run a real task.
            self.forge = self.root / "forge"
            tools = LANE_DIR.parent
            (self.forge / "tools").mkdir(parents=True)
            ignore = shutil.ignore_patterns("__pycache__", ".pytest_cache")
            for entry in tools.iterdir():
                dest = self.forge / "tools" / entry.name
                if entry.name in ("lane", "onboard", "hooks", "gh"):  # hooks: targets resolve under the root
                    shutil.copytree(entry, dest, ignore=ignore)
                else:
                    dest.symlink_to(entry)
            self.lane_dir = self.forge / "tools" / "lane"
            self.manifest = self.forge / "projects.toml"
            self.write_manifest()
            self.write_stub_mise(97, writes_env=False)
        return self

    MISE_CALLS = "mise-calls.log"

    def write_manifest(self, lane3_env_task: str | None = None,
                       raw: str | None = None, *, at: Path | None = None) -> None:
        """A fixture `projects.toml` whose one project's `path` is this
        tree's main checkout (harmonic-forge#875). Written to the fixture
        forge root's own manifest unless `at` names another file."""
        if raw is None:
            task_line = (f'lane3_env_task = "{lane3_env_task}"\n'
                         if lane3_env_task is not None else "")
            raw = (
                "[[project]]\n"
                'name = "fixture"\nprefix = "X"\nrepo = "example/fixture"\n'
                f'account = "vitalharmony"\npath = "{self.main}"\nonboarded = true\nworkspace = "vh"\n'
                "[project.protocol]\n"
                'worktree_name = "{checkout}-lane{lane}"\n'
                'l1_post_task = "l1-post"\nlane_comment_task = "lane-comment"\n'
                'gate_checkout_task = "gate-checkout"\nlane3_begin_task = "lane3-begin"\n'
                'lane3_end_task = "lane3-end"\ngate_task = "check"\nruns_lane3 = true\n' + task_line)
        # harmonic-forge#1507: the launcher resolves the fixture origin's
        # account (vitalharmony/harmonic-forge, bc.build_fixture_tree) through
        # THIS manifest, so it registers that repo -- at a path that is not
        # the fixture checkout, so the session label stays bare.
        if 'repo = "vitalharmony/harmonic-forge"' not in raw:  # a re-read manifest has it
          raw += ("\n[[project]]\n"
                'name = "origin-fixture"\nprefix = "Q"\nrepo = "vitalharmony/harmonic-forge"\n'
                f'account = "vitalharmony"\npath = "{self.root / "unregistered-path"}"\n'
                'onboarded = false\nworkspace = "vh"\n')
        if "[accounts.vitalharmony]" not in raw:  # harmonic-forge#1528: lane slots are declared
            raw += "\n[accounts.vitalharmony]\nlane_slots = true\n"
        (at or self.manifest).write_text(raw)

    @staticmethod
    def define_tasks(checkout: Path, *names: str) -> None:
        """Write `checkout`'s mise.toml defining exactly `names` -- what the
        stub `mise` below reads to decide whether a task exists."""
        (checkout / "mise.toml").write_text(
            "".join(f'[tasks.{name}]\nrun = "true"\n' for name in names))

    def write_stub_mise(self, exit_code: int, *, writes_env: bool = True) -> None:
        """A stub `mise` first on PATH. It records its cwd, whether LANE was
        set, and its arguments, and -- like real mise -- knows only the tasks
        its cwd's mise.toml defines: `tasks ls --name-only` lists them, and
        `run <unknown>` fails with "no task found" (preclose survivor 1: a
        stub that accepts any task name cannot represent a task missing at a
        ref). `run <defined> -- --root <dir>` exits `exit_code`, and -- when
        that is 0 and `writes_env` -- stands in for a provisioner by writing a
        real (synthetic) <dir>/backend/.env."""
        calls = self.root / self.MISE_CALLS
        write = ('mkdir -p "$root/backend" && rm -f "$root/backend/.env" && '
                 'printf "SYNTHETIC=provisioned\\n" > "$root/backend/.env"\n'
                 if writes_env and exit_code == 0 else "")
        body = f"""#!/usr/bin/env bash
printf "%s|%s|%s\\n" "$PWD" "${{LANE-unset}}" "$*" >> "{calls}"
names() {{ [ -f mise.toml ] && sed -n 's/^\\[tasks\\.\\(.*\\)\\]$/\\1/p' mise.toml; return 0; }}
case "$1" in
  tasks) names; exit 0 ;;
  run)
    task="$2"; shift 2
    if ! names | grep -qxF -- "$task"; then
      echo "mise ERROR no task $task found" >&2; exit 1
    fi
    [ "${{1:-}}" = "--" ] && shift
    root=""; [ "${{1:-}}" = "--root" ] && root="$2"
    [ -n "$root" ] || {{ echo "stub mise: run without --root <dir>" >&2; exit 64; }}
    {write}    exit {exit_code} ;;
esac
exit 0
"""
        stub = self.stub_bin / "mise"
        stub.write_text(body)
        stub.chmod(0o755)

    def mise_calls(self) -> list[str]:
        """Every `mise run ...` the stub saw. Other subcommands are dropped:
        `tasks ls` is a lookup (the env step's and `_lane_cleanup.sh`'s own
        `pc-down` probe), not a task run."""
        path = self.root / self.MISE_CALLS
        lines = path.read_text().splitlines() if path.exists() else []
        return [line for line in lines if line.split("|", 2)[2].startswith("run ")]

    def __exit__(self, *exc):
        self._tmp.cleanup()
        return False

    def run(self, lane: str, args: list[str], **env_overrides) -> dict:
        env_overrides = {"HOME": str(self.home), "HARMONIC_FORGE_ROOT": str(self.forge), **env_overrides}
        return bc.capture_cell(self.lane_dir, self.main, self.stub_bin, lane, args,
                               env_overrides=env_overrides)

    def run_script(self, script: str, args: list[str] | None = None,
                   **env_overrides) -> subprocess.CompletedProcess:
        env = dict(os.environ)
        for key in ("LANE", "LANE_AGENT", "LANE_CLI", "LANE_PERMISSION_MODE",
                    "LANE_DEFAULT_MODEL", "LANE_DEFAULT_EFFORT",
                    "CLAUDE_CODE_EFFORT_LEVEL", "ANTHROPIC_MODEL",
                    "ANTHROPIC_DEFAULT_OPUS_MODEL", "ANTHROPIC_DEFAULT_SONNET_MODEL",
                    "ANTHROPIC_DEFAULT_FABLE_MODEL", "ANTHROPIC_DEFAULT_HAIKU_MODEL",
                    "GH_CONFIG_DIR",
                    # harmonic-forge#1014: a run inside a lane pane must never
                    # retitle it, nor inherit a label.
                    "TMUX", "TMUX_PANE", "LANE_LABEL",
                    # harmonic-forge#1655: a lane session exports its temp root.
                    "CLAUDE_CODE_TMPDIR",
                    # harmonic-forge#1525/#1526: pinned below to the fixture's.
                    "XDG_CONFIG_HOME", "HARMONIC_FORGE_ROOT"):
            env.pop(key, None)
        env["PATH"] = f"{self.stub_bin}{os.pathsep}{env['PATH']}"
        env.update(HOME=str(self.home), HARMONIC_FORGE_ROOT=str(self.forge))
        env.update(env_overrides)
        bc.pin_forge_root(env, self.lane_dir)
        return subprocess.run(
            ["bash", str(self.lane_dir / script), *(args or [])],
            cwd=self.main, env=env, capture_output=True, text=True)


def _agent_args(cell: dict) -> list[str]:
    """The agent command and its flags -- argv past systemd-inhibit's own."""
    return cell["argv"][5:]


def _why(cell: dict) -> str:
    return next(a for a in cell["argv"] if a.startswith("--why="))[len("--why="):]


def _code_only(path: Path) -> str:
    """A script's executable lines, with comments and here-doc prose removed.

    Every one of these launchers documents the mutation it no longer performs,
    quoting the original line -- which is required (the handoff's
    Read-Before-Edit instruction) and which makes a naive substring search over
    the whole file assert the opposite of what it means to.
    """
    lines = []
    in_heredoc = False
    for line in path.read_text().splitlines():
        if in_heredoc:
            if line.strip() == "EOF":
                in_heredoc = False
            continue
        if line.lstrip().startswith("#"):
            continue
        if "<<EOF" in line or "<<'EOF'" in line:
            in_heredoc = True
        lines.append(line)
    return "\n".join(lines)


class FixtureCommandErrors(unittest.TestCase):
    """harmonic-forge#1549: a failed fixture setup command names its stderr."""

    def test_a_failing_command_carries_its_stderr(self):
        with self.assertRaises(subprocess.CalledProcessError) as caught:
            # Built at run time, so the expected text never appears in the
            # command line that CalledProcessError's base message echoes.
            bc._run([sys.executable, "-c",
                     "import sys; sys.stderr.write('fatal: ' + 'the ' + 'cause'); sys.exit(128)"])
        self.assertEqual(caught.exception.returncode, 128)
        self.assertIn("fatal: the cause", str(caught.exception))

    def test_non_utf8_stderr_is_decoded_not_raised(self):
        with self.assertRaises(subprocess.CalledProcessError) as caught:
            bc._run([sys.executable, "-c",
                     "import sys; sys.stderr.buffer.write(b'bad \\xff byte'); sys.exit(1)"])
        self.assertIn("bad � byte", str(caught.exception))

    def test_the_fixture_repo_runs_no_background_gc(self):
        # The flake's cause: background auto-gc's `worktree prune` raced
        # `git worktree add`. Pinned by what git actually does, read from its
        # trace2 event log, not by config values (preclose rounds 1 and 2:
        # a config read can be satisfied by inherited config, or by writes
        # that land after the commit and fetch that start maintenance).
        # Inherited config is shut out, so only the fixture's own writes count.
        with tempfile.TemporaryDirectory() as tmp:
            trace = Path(tmp) / "trace2.json"
            env = {"GIT_TRACE2_EVENT": str(trace), "GIT_CONFIG_GLOBAL": os.devnull,
                   "GIT_CONFIG_NOSYSTEM": "1"}
            with unittest.mock.patch.dict(os.environ, env):
                for key in [k for k in os.environ if k.startswith("GIT_CONFIG_")
                            and k not in env]:
                    os.environ.pop(key)
                bc.build_fixture_tree((Path(tmp) / "tree").resolve())
            events = [json.loads(line) for line in trace.read_text().splitlines()]
            argv = {e["sid"]: e.get("argv", []) for e in events if e.get("event") == "start"}
            # Non-vacuity: the trace saw the commands that start maintenance.
            started = {a[1] for a in argv.values() if len(a) > 1}
            self.assertTrue({"commit", "fetch"} <= started, started)
            spawns = [(argv.get(e["sid"], []), e.get("argv", [])) for e in events
                      if e.get("event") == "child_start"
                      and {"maintenance", "gc"} & set(e.get("argv", []))]
            # The one allowed spawn: receive-pack in the bare origin, which has
            # no worktrees to prune.
            in_fixture = [(parent, child) for parent, child in spawns
                          if not any("receive-pack" in part for part in parent)]
            self.assertEqual(in_fixture, [])


# ---------------------------------------------------------------------------
# TC1 / TC9 -- all 9 lane x agent combinations
# ---------------------------------------------------------------------------
class NineCombinations(unittest.TestCase):
    """TC1: every combination resolves to the correct worktree, LANE,
    LANE_AGENT, GH_CONFIG_DIR and flag set.  TC9: and names the real agent."""

    EXPECTED_CWD = {"1": "proj", "2": "proj-lane2", "3": "proj-lane3"}
    EXPECTED_DISPLAY = {"claude": "Claude Code", "codex": "Codex"}
    EXPECTED_WHY_PREFIX = {"1": "Lane 1", "2": "Lane 2 (implementer)",
                           "3": "Lane 3 (gate)"}

    @needs_trusted_lane3_policy
    def test_all_nine_combinations_launch_correctly(self):
        with _FixtureTree() as tree:
            for lane in ("1", "2", "3"):
                for agent in ("claude", "codex"):
                    with self.subTest(lane=lane, agent=agent):
                        cell = tree.run(lane, [], **{"LANE_CLI": agent})
                        self.assertTrue(cell["launched"], cell.get("stderr"))
                        self.assertEqual(
                            Path(cell["cwd"]).name, self.EXPECTED_CWD[lane])
                        self.assertEqual(cell["env"]["LANE"], lane)
                        self.assertEqual(cell["env"]["LANE_AGENT"], agent)
                        self.assertEqual(
                            cell["env"]["GH_CONFIG_DIR"],
                            str(tree.home / ".config" / "gh-accounts" / f"vitalharmony-lane{lane}"))
                        # The agent's own command is always the first token
                        # after any env(1) prefix.
                        self.assertIn(agent, _agent_args(cell))

    @needs_trusted_lane3_policy
    def test_why_string_names_the_actual_agent(self):
        """TC9 -- AC7.  Every launcher said 'Claude Code' unconditionally."""
        with _FixtureTree() as tree:
            for lane in ("1", "2", "3"):
                for agent in ("claude", "codex"):
                    with self.subTest(lane=lane, agent=agent):
                        cell = tree.run(lane, [], **{"LANE_CLI": agent})
                        self.assertEqual(
                            _why(cell),
                            f"{self.EXPECTED_WHY_PREFIX[lane]} "
                            f"{self.EXPECTED_DISPLAY[agent]} session")

    def test_agent_flag_selects_the_agent(self):
        """AC1 -- `--agent` is the canonical interface, not just LANE_CLI."""
        with _FixtureTree() as tree:
            for agent in ("claude", "codex"):
                with self.subTest(agent=agent):
                    cell = tree.run("1", ["--agent", agent])
                    self.assertTrue(cell["launched"], cell.get("stderr"))
                    self.assertEqual(cell["env"]["LANE_AGENT"], agent)

    def test_native_args_pass_through_after_a_bare_double_dash(self):
        """AC1 -- 'native CLI args passed after `--`'."""
        with _FixtureTree() as tree:
            # harmonic-forge#840: `-p` is refused at a Codex lane, so a plain
            # flag the deny list does not name stands in for it.
            cell = tree.run("1", ["--agent", "codex", "--", "--model", "hello"])
            self.assertTrue(cell["launched"], cell.get("stderr"))
            # harmonic-forge#756: lane 1's private TMPDIR grant + sandbox keys.
            self.assertEqual(_agent_args(cell),
                             ["codex", "--sandbox", "danger-full-access", "--add-dir",
                              f"{tree.home}/.cache/codex-lane-tmp/lane1",
                              "--add-dir", f"{tree.home}/.claude/state/preclose",
                              "--no-daemon", *CodexLaneTmp.KEYS, "--model", "hello"])

    def test_double_dash_protects_a_literal_agent_argument(self):
        """The escape hatch, if an agent CLI ever grows its own --agent."""
        with _FixtureTree() as tree:
            cell = tree.run("1", ["--agent", "codex", "--", "--agent", "x"])
            self.assertTrue(cell["launched"], cell.get("stderr"))
            # harmonic-forge#756: lane 1's private TMPDIR grant + sandbox keys.
            self.assertEqual(_agent_args(cell),
                             ["codex", "--sandbox", "danger-full-access", "--add-dir",
                              f"{tree.home}/.cache/codex-lane-tmp/lane1",
                              "--add-dir", f"{tree.home}/.claude/state/preclose",
                              "--no-daemon", *CodexLaneTmp.KEYS, "--agent", "x"])


# ---------------------------------------------------------------------------
# TC2 / TC3 -- the closed registry rejects, and execs nothing
# ---------------------------------------------------------------------------
class ClosedRegistry(unittest.TestCase):

    def test_unknown_agent_exits_nonzero_and_execs_nothing(self):
        """TC2 -- AC3.  Verify no process was spawned, not merely that an
        error printed: the stub systemd-inhibit writes its capture file if and
        only if it ran, so an absent file is proof nothing was execed."""
        with _FixtureTree() as tree:
            cell = tree.run("1", ["--agent", "bogus"])
            self.assertFalse(cell["launched"])
            self.assertNotEqual(cell["returncode"], 0)
            self.assertIn("bogus", cell["stderr"])
            self.assertIn("Nothing was launched", cell["stderr"])

    def test_unknown_agent_is_rejected_at_every_lane(self):
        with _FixtureTree() as tree:
            for lane in ("1", "2", "3"):
                with self.subTest(lane=lane):
                    cell = tree.run(lane, ["--agent", "not-an-agent"])
                    self.assertFalse(cell["launched"])
                    self.assertNotEqual(cell["returncode"], 0)

    def test_gemini_is_not_selectable(self):
        """harmonic-forge#1113 AC1/AC6: the Gemini CLI is retired, so neither
        `--agent gemini` nor `LANE_CLI=gemini` launches, at any lane -- the
        registry's closed-list refusal, never an exec attempt."""
        with _FixtureTree() as tree:
            for lane in ("1", "2", "3"):
                for how, args, env in (("--agent", ["--agent", "gemini"], {}),
                                       ("LANE_CLI", [], {"LANE_CLI": "gemini"})):
                    with self.subTest(lane=lane, how=how):
                        cell = tree.run(lane, args, **env)
                        self.assertFalse(cell["launched"], cell.get("stderr"))
                        self.assertNotEqual(cell["returncode"], 0)
        source = (LANE_DIR / "_agent_registry.sh").read_text()
        self.assertNotIn("[gemini", source)

    def test_agent_and_lane_cli_together_is_an_error(self):
        """TC3 -- AC3.  Neither wins; ADR-007 § 3 rejects a precedence rule."""
        with _FixtureTree() as tree:
            cell = tree.run("1", ["--agent", "claude"], LANE_CLI="codex")
            self.assertFalse(cell["launched"])
            self.assertNotEqual(cell["returncode"], 0)
            self.assertIn("mutually exclusive", cell["stderr"])

    def test_empty_agent_value_is_rejected(self):
        with _FixtureTree() as tree:
            for args in (["--agent", ""], ["--agent="]):
                with self.subTest(args=args):
                    cell = tree.run("1", args)
                    self.assertFalse(cell["launched"])
                    self.assertIn("--agent requires a value", cell["stderr"])

    def test_agent_alias_resolves_by_prefix(self):
        """LANE_CLI is retained for aliases (ADR-007 § 3): claude-api is the
        claude agent running a wrapper binary, and still execs the wrapper."""
        with _FixtureTree() as tree:
            cell = tree.run("1", [], LANE_CLI="claude-api")
            self.assertTrue(cell["launched"], cell.get("stderr"))
            self.assertEqual(cell["env"]["LANE_AGENT"], "claude")
            self.assertEqual(_agent_args(cell)[0], "claude-api")

    def test_unregistered_lane_cli_is_refused(self):
        """A deliberate tightening beyond AC8's literal wording, enumerated in
        the completion report: before this change an unmatched LANE_CLI fell
        through to bare passthrough and silently received NO policy injection
        and NO version floor.  An agent-selection path that bypasses the
        registry is the 'reads as enforced but isn't' failure this issue
        removes."""
        with _FixtureTree() as tree:
            cell = tree.run("1", [], LANE_CLI="totally-unknown-cli")
            self.assertFalse(cell["launched"])
            self.assertIn("matches no registered agent", cell["stderr"])

    def test_ack_stale_is_rejected_outside_lane3(self):
        with _FixtureTree() as tree:
            for lane in ("1", "2"):
                with self.subTest(lane=lane):
                    cell = tree.run(lane, ["--ack-stale", "why"])
                    self.assertFalse(cell["launched"])
                    self.assertIn("Lane 3 option", cell["stderr"])


# ---------------------------------------------------------------------------
# NC5 -- the registry source is not fail-open
# ---------------------------------------------------------------------------
class RegistryIntegrity(unittest.TestCase):
    """A missing or half-parsed registry lets execution continue with a
    partially-defined registry, no error, even under `set -euo pipefail`.  That
    is a launcher that reads as protected and is not."""

    def _copy_lane_dir(self, root: Path) -> Path:
        dest = _lane_dir_in_forge(root)
        _place_route_mod(dest)
        _place_hook_set(dest)
        for name in ("lane1", "lane2", "lane3", "_lane_args.sh",
                     "_cli_launch.sh", "_lane_cleanup.sh", "_agent_registry.sh",
                     "_gh_config_dir.sh", "_lane_refresh.sh", "_lane_identity.sh", "_lane_forge_root.sh"):
            (dest / name).write_text((LANE_DIR / name).read_text())
        (dest / "policies").mkdir()
        for policy in (LANE_DIR / "policies").glob("*.toml"):
            (dest / "policies" / policy.name).write_text(policy.read_text())
        return dest

    def _run_with_broken_registry(self, mutate) -> dict:
        with _FixtureTree() as tree:
            lane_dir = self._copy_lane_dir(tree.root)
            mutate(lane_dir / "_agent_registry.sh")
            return bc.capture_cell(lane_dir, tree.main, tree.stub_bin, "1", [],
                                   env_overrides={"LANE_CLI": "claude", "HOME": str(tree.home), "HARMONIC_FORGE_ROOT": str(tree.forge)})

    def test_missing_registry_refuses_to_launch(self):
        cell = self._run_with_broken_registry(lambda p: p.unlink())
        self.assertFalse(cell["launched"])
        self.assertNotEqual(cell["returncode"], 0)

    def test_truncated_registry_refuses_to_launch(self):
        def truncate(path: Path) -> None:
            # Keep only the first table, so the file parses but the registry is
            # incomplete -- the failure mode a syntax check would not catch.
            text = path.read_text()
            path.write_text(text[:text.index("declare -A AGENT_VERSION_MIN")])

        cell = self._run_with_broken_registry(truncate)
        self.assertFalse(cell["launched"])
        self.assertNotEqual(cell["returncode"], 0)

    def test_corrupt_registry_refuses_to_launch(self):
        def corrupt(path: Path) -> None:
            path.write_text(path.read_text() + "\nthis is ( not valid bash\n")

        cell = self._run_with_broken_registry(corrupt)
        self.assertFalse(cell["launched"])
        self.assertNotEqual(cell["returncode"], 0)

    NEW_665_ATTRS = ("AGENT_MODEL_FLAG", "AGENT_MODEL_FLAG_ENV",
                     "AGENT_MODEL_FLAG_VALUE", "AGENT_EFFORT_FLAG",
                     "AGENT_EFFORT_FLAG_ENV", "AGENT_EFFORT_FLAG_VALUE",
                     "AGENT_EFFORT_LEVELS", "AGENT_LAUNCH_REFUSED_ENV")

    def test_every_665_attribute_is_required(self):
        """harmonic-forge#665 TC8: dropping any new attribute's claude entry
        refuses the launch -- even with ANTHROPIC_MODEL set, the case where a
        swallowed lookup would let a refused launch through."""
        import re
        for attr in self.NEW_665_ATTRS:
            with self.subTest(attr=attr):
                def drop(path: Path, attr=attr) -> None:
                    text = path.read_text()
                    block = re.search(rf"declare -A {attr}=\(\n(.*?)\n\)", text, re.S)
                    self.assertIsNotNone(block, attr)
                    body = re.sub(r"^  \[claude(:1)?\]=.*\n?", "", block.group(1), count=1, flags=re.M)
                    self.assertNotEqual(body, block.group(1), attr)
                    path.write_text(text[:block.start(1)] + body + text[block.end(1):])

                cell = self._run_with_broken_registry(drop)
                self.assertFalse(cell["launched"], cell.get("stderr"))
                self.assertNotEqual(cell["returncode"], 0)

    def test_every_lane_slot_of_the_default_tables_is_required(self):
        """harmonic-forge#1325: a default missing for any agent at any lane
        refuses a Lane 1 launch too. The message is asserted, since
        `registry_lookup` also refuses when Lane 1's own slot is missing."""
        import re
        for attr, what in (("AGENT_MODEL_FLAG_VALUE", "model"),
                           ("AGENT_EFFORT_FLAG_VALUE", "effort")):
            for agent in ("claude", "codex"):
                for lane in (1, 2, 3):
                    with self.subTest(attr=attr, agent=agent, lane=lane):
                        def drop(path: Path, attr=attr, agent=agent, lane=lane) -> None:
                            text = path.read_text()
                            block = re.search(rf"declare -A {attr}=\(\n(.*?)\n\)", text, re.S)
                            self.assertIsNotNone(block, attr)
                            body, dropped = re.subn(
                                rf"\[{agent}:{lane}\]=(\"[^\"]*\"|\S*)", "", block.group(1))
                            self.assertEqual(dropped, 1, f"{attr}[{agent}:{lane}]")
                            path.write_text(text[:block.start(1)] + body + text[block.end(1):])

                        cell = self._run_with_broken_registry(drop)
                        self.assertFalse(cell["launched"], cell.get("stderr"))
                        self.assertIn(
                            f"no default {what} declared for {agent} at lane {lane}",
                            cell["stderr"])

    def test_an_unmutated_copy_launches(self):
        """What makes every refusal in this class non-vacuous."""
        cell = self._run_with_broken_registry(lambda path: None)
        self.assertTrue(cell["launched"], cell.get("stderr"))

    def test_every_1307_attribute_is_required(self):
        """harmonic-forge#1307: dropping either new table's claude entry
        refuses the launch rather than reading it as "no set" / "no refusal"."""
        import re
        for attr in ("AGENT_HOOK_SET", "AGENT_HOOKS_REFUSED_ENV"):
            with self.subTest(attr=attr):
                def drop(path: Path, attr=attr) -> None:
                    text = path.read_text()
                    block = re.search(rf"declare -A {attr}=\(\n(.*?)\n\)", text, re.S)
                    self.assertIsNotNone(block, attr)
                    body = re.sub(r"^  \[claude\]=.*\n?", "", block.group(1), count=1, flags=re.M)
                    self.assertNotEqual(body, block.group(1), attr)
                    path.write_text(text[:block.start(1)] + body + text[block.end(1):])

                cell = self._run_with_broken_registry(drop)
                self.assertFalse(cell["launched"], cell.get("stderr"))
                self.assertIn(f"{attr}[claude] is not defined", cell["stderr"])

    def test_a_hook_set_with_no_flag_is_an_integrity_failure(self):
        def no_flag(path: Path) -> None:
            text = path.read_text()
            old = 'declare -A AGENT_POLICY_FLAG=(\n  [claude]="--settings"'
            self.assertIn(old, text)
            path.write_text(text.replace(old, 'declare -A AGENT_POLICY_FLAG=(\n  [claude]=""', 1))

        cell = self._run_with_broken_registry(no_flag)
        self.assertFalse(cell["launched"])
        self.assertIn("the set could not be passed", cell["stderr"])

    def test_refused_env_lookup_failure_is_not_swallowed(self):
        """Even if AGENT_LAUNCH_REFUSED_ENV left the required list, a missing
        entry must still stop the launch rather than skip the refusal loop."""
        def drop_from_required_and_entry(path: Path) -> None:
            text = path.read_text()
            text = text.replace(" AGENT_LAUNCH_REFUSED_ENV\n)", "\n)", 1)
            import re
            text = re.sub(r"(declare -A AGENT_LAUNCH_REFUSED_ENV=\(\n)  \[claude\]=.*\n", r"\1", text, count=1)
            path.write_text(text)

        with _FixtureTree() as tree:
            lane_dir = self._copy_lane_dir(tree.root)
            registry = lane_dir / "_agent_registry.sh"
            drop_from_required_and_entry(registry)
            self.assertNotIn("AGENT_LAUNCH_REFUSED_ENV\n)", registry.read_text())
            cell = bc.capture_cell(lane_dir, tree.main, tree.stub_bin, "1", [],
                                   env_overrides={"LANE_CLI": "claude",
                                                  "HOME": str(tree.home), "HARMONIC_FORGE_ROOT": str(tree.forge),
                                                  "ANTHROPIC_MODEL": "opus"})
        self.assertFalse(cell["launched"], cell.get("stderr"))
        self.assertNotEqual(cell["returncode"], 0)

    def test_registry_lookup_has_no_default_fallback(self):
        """NC5: no `:-` anywhere in the registry's own lookups.  A default turns
        'the registry does not describe this agent' into 'the agent has no
        safety flags', which is the fail-open shape ADR-007 § 7 names."""
        source = _code_only(LANE_DIR / "_agent_registry.sh")
        body = source[source.index("registry_lookup()"):]
        self.assertNotIn(":-", body)

    def test_every_agent_declares_a_policy_slot_for_every_lane(self):
        """NC7: an empty slot is declared EMPTY, not omitted, so a later issue
        fills a declared field rather than reopening the launcher."""
        source = (LANE_DIR / "_agent_registry.sh").read_text()
        for agent in ("claude", "codex"):
            for lane in ("1", "2", "3"):
                with self.subTest(agent=agent, lane=lane):
                    self.assertIn(f"[{agent}:{lane}]", source)


# ---------------------------------------------------------------------------
# TC4 -- LANE and LANE_AGENT reach the child and cannot be set by passthrough
# ---------------------------------------------------------------------------
class LaneSlotCredential(unittest.TestCase):
    """harmonic-forge#1396 AC4: a lane launches only on its own slot's token, and
    refuses rather than falling back to the shared slot. harmonic-forge#1577 AC1:
    the token is checked at launch but never reaches the agent's environment."""

    def test_each_lane_exports_its_own_slot_and_no_token(self):
        with _FixtureTree() as tree:
            for lane in ("1", "2", "3"):
                with self.subTest(lane=lane):
                    cell = tree.run(lane, [], LANE_CLI="claude")
                    self.assertTrue(cell["launched"], cell.get("stderr"))
                    self.assertEqual(cell["env"]["GH_CONFIG_DIR"],
                                     str(tree.home / ".config" / "gh-accounts" / f"vitalharmony-lane{lane}"))
                    # harmonic-forge#1577 AC1 / kill check 1: no token reaches the agent.
                    self.assertIsNone(cell["env"]["GH_TOKEN"])

    def test_a_missing_or_bad_lane_token_refuses_and_launches_nothing(self):
        for damage in ("no-slot", "no-token", "bad-token"):
            with self.subTest(damage), _FixtureTree() as tree:
                slot = tree.home / ".config" / "gh-accounts" / "vitalharmony-lane1"
                if damage == "no-slot":
                    shutil.rmtree(slot)
                elif damage == "no-token":
                    (slot / "token").unlink()
                else:
                    (slot / "token").write_text("wrong\n")
                cell = tree.run("1", [], LANE_CLI="claude")
                self.assertFalse(cell["launched"])
                self.assertIn("harmonic-forge#1396", cell.get("stderr", ""))


class LaneEnvironment(unittest.TestCase):

    def test_lane_and_lane_agent_reach_the_child_process(self):
        with _FixtureTree() as tree:
            cell = tree.run("2", [], LANE_CLI="codex")
            self.assertEqual(cell["env"]["LANE"], "2")
            self.assertEqual(cell["env"]["LANE_AGENT"], "codex")

    def test_passthrough_args_cannot_set_lane_or_lane_agent(self):
        """AC2, stated precisely.  A launcher cannot enforce immutability --
        `readonly` does not survive `exec`.  What IS true, and what this
        asserts, is the structural property of process environments: a child
        cannot alter its parent's, so the values every hook subprocess reads
        are fixed by how the session was started."""
        with _FixtureTree() as tree:
            cell = tree.run("2", ["--", "LANE=1", "LANE_AGENT=claude"],
                            LANE_CLI="codex")
            self.assertTrue(cell["launched"], cell.get("stderr"))
            self.assertEqual(cell["env"]["LANE"], "2")
            self.assertEqual(cell["env"]["LANE_AGENT"], "codex")
            # The tokens are forwarded to the agent verbatim, as arguments --
            # they simply are not environment assignments.
            self.assertIn("LANE=1", _agent_args(cell))

    def test_lane_env_is_set_before_the_agent_is_resolved(self):
        """A pre-existing LANE in the operator's shell must not leak through."""
        with _FixtureTree() as tree:
            cell = tree.run("3", [], LANE_CLI="codex", LANE="1")
            self.assertTrue(cell["launched"], cell.get("stderr"))
            self.assertEqual(cell["env"]["LANE"], "3")


# ---------------------------------------------------------------------------
# TC5 -- safety flags cannot be removed or contradicted via passthrough
# ---------------------------------------------------------------------------
class SafetyFlagsUnremovable(unittest.TestCase):
    """AC4.  The deny list is DERIVED from the same declaration that injects
    the flag, so the two cannot drift -- that derivation is what is tested
    here, not a hand-maintained second list."""

    @needs_trusted_lane3_policy
    def test_lane3_launch_flags_match_the_committed_closed_list(self):
        """The amendment gate (harmonic-forge#322 required change 9).

        Originally `test_lane3_declares_no_safety_flag_for_any_agent_today`,
        asserting the list was EMPTY -- AC4 was vacuous at Lane 3 because Codex's
        `--sandbox read-only` had been dropped (five live-verified escalation
        paths on codex-cli 0.150.1) and Claude got no new flag.

        harmonic-forge#326 was amendment 1: it filled a declared-empty
        `AGENT_LANE_POLICY` slot for an agent since retired
        (harmonic-forge#1113), and THIS TEST FAILED until its flag was added
        to lane3_safety_additions.txt -- which is exactly the gate working. So the assertion generalizes rather than
        relaxes: whatever a Lane 3 launch adds beyond the pre-#322 baseline must
        appear on the committed list, and nothing else may.

        Note on why this test carries the gate rather than the AC8 comparator:
        `baseline_capture.compare()` only inspects Claude and Codex cells
        (`AC8_AGENTS`), so this test, not `--compare`, is the enforcement for
        any Lane 3 flag the list declares.
        """
        additions = set(bc._load_lane3_additions(ADDITIONS))
        baseline = json.loads(BASELINE.read_text())["cells"]
        with _FixtureTree() as tree:
            for agent in ("claude", "codex"):
                with self.subTest(agent=agent):
                    cell = tree.run("3", [], LANE_CLI=agent)
                    self.assertTrue(cell["launched"], cell.get("stderr"))
                    # Compare against the baseline WITH AC2/AC7's declared
                    # deltas applied, so the agent-aware `--why` string is not
                    # mistaken for an undeclared Lane 3 safety addition.
                    expected = bc._apply_declared_deltas(
                        baseline[f"lane3/{agent}/none"], agent,
                        f"lane3/{agent}/none")
                    was = set(expected["argv"])
                    now = set(cell["argv"])
                    undeclared = {a for a in now - was if a.startswith("-")}
                    self.assertLessEqual(
                        undeclared, additions,
                        f"{agent} Lane 3 gained {sorted(undeclared - additions)} "
                        f"which is not on lane3_safety_additions.txt -- amend "
                        f"that list in its own issue, or drop the flag")

    @needs_trusted_lane3_policy
    def test_claude_lane3_carries_no_codex_flag(self):
        """Claude Lane 3 gets no `--admin-policy` and not Codex's sandbox
        (unchanged by harmonic-forge#644, which only touches Codex). Its own
        policy, `--settings`, arrived with harmonic-forge#878 -- see
        ClaudeLane3Settings."""
        with _FixtureTree() as tree:
            args = _agent_args(tree.run("3", [], LANE_CLI="claude"))
            self.assertNotIn("--admin-policy", args)
            self.assertNotIn("--sandbox", args)

    def test_codex_lane3_gains_sandbox_and_add_dir(self):
        """harmonic-forge#644: unlike Claude above, Codex Lane 3 DOES carry a
        launcher-supplied safety grant now -- the OS sandbox plus a
        forge-owned write-guard hook (`lane3_codex_write_guard.py`), not a
        `.codex/hooks.json`-only enforcement path as the prior test assumed."""
        with _FixtureTree() as tree:
            args = _agent_args(tree.run("3", [], LANE_CLI="codex"))
            self.assertIn("--sandbox", args)
            # harmonic-forge#840: no sandbox, ever, at any Codex lane.
            self.assertEqual(args[args.index("--sandbox") + 1], "danger-full-access")
            self.assertIn("--add-dir", args)
            self.assertTrue(
                args[args.index("--add-dir") + 1].endswith("Harmonic_Projects/testplan"))

    def test_codex_lane3_sandbox_and_add_dir_reach_resume_last(self):
        """NC2 (Lane 1's check of Plan F644): the grant is injected globally,
        before the subcommand, so it reaches a `resume --last` launch too --
        not only the bare form above. `resume`/`--last` are passthrough
        (step 5), injected after the launcher's own flags (step 4b), so the
        result is `codex --sandbox danger-full-access --add-dir <testplan>
        --no-daemon resume --last` (harmonic-forge#754 added the step-4c
        `--no-daemon`), never the injection moved after the subcommand.
        harmonic-forge#756 added two more `--add-dir`s and the two `-c`
        sandbox keys, all still before the subcommand."""
        with _FixtureTree() as tree:
            cell = tree.run("3", ["resume", "--last"], LANE_CLI="codex")
            self.assertTrue(cell["launched"], cell.get("stderr"))
            args = _agent_args(cell)
            home = str(tree.home)
            self.assertEqual(args, [
                "codex", "--sandbox", "danger-full-access",
                "--add-dir", f"{home}/Harmonic_Projects/testplan",
                "--add-dir", f"{home}/.cache/codex-lane-tmp/lane3",
                "--add-dir", f"{home}/.cache/cymagraph",
                "--no-daemon",
                "-c", "sandbox_workspace_write.exclude_slash_tmp=true",
                "-c", "sandbox_workspace_write.exclude_tmpdir_env_var=true",
                "resume", "--last"])

    def test_codex_lane3_caller_sandbox_denied(self):
        """A caller-supplied `--sandbox` at codex:3 is refused outright and
        nothing launches (harmonic-forge#644 NC1/AC4) -- unlike `--add-dir`
        below, `--sandbox` cannot be silently overridden without risking a
        widen to `danger-full-access`."""
        with _FixtureTree() as tree:
            denied = tree.run("3", ["--sandbox", "danger-full-access"], LANE_CLI="codex")
            self.assertFalse(denied["launched"])
            self.assertIn("cannot be set, removed, or contradicted", denied["stderr"])

    def test_every_codex_lane_launches_with_no_sandbox_exactly_once(self):
        """harmonic-forge#840 AC1: the launcher injects `--sandbox
        danger-full-access` at Lanes 1, 2 and 3, independent of
        ~/.codex/config.toml, and exactly once (codex hard-errors on two)."""
        with _FixtureTree() as tree:
            for lane in ("1", "2", "3"):
                with self.subTest(lane=lane):
                    cell = tree.run(lane, [], LANE_CLI="codex")
                    self.assertTrue(cell["launched"], cell.get("stderr"))
                    args = _agent_args(cell)
                    self.assertEqual(args.count("--sandbox"), 1)
                    self.assertEqual(args[args.index("--sandbox") + 1], "danger-full-access")
                    self.assertNotIn("workspace-write", args)

    SANDBOX_RESTORING = (
        ["--sandbox", "read-only"],
        ["--sandbox=workspace-write"],
        ["-s", "workspace-write"],
        ["-sread-only"],          # clap accepts a short option's value glued on
        ["--full-auto"],          # implies workspace-write (older CLIs)
        ["--approve-for-me"],     # codex-cli 0.159.2: "using the workspace-write sandbox"
        ["-c", 'sandbox_permissions=["disk-full-read-access"]'],
        ["-c", "sandbox_mode=workspace-write"],
        ["--config=sandbox_mode=read-only"],
        ["-csandbox_mode=read-only"],
        ["-c=sandbox_mode=read-only"],
        ["-c", '"sandbox_mode"="read-only"'],   # quoted TOML key (F840 preclose)
        # F840 pass 2: whitespace around the key, which codex 0.159.2 honors.
        ["-c", 'sandbox_mode = "read-only"'],
        ["-c", ' sandbox_mode="read-only"'],
        ["-c", 'sandbox_mode\t="read-only"'],
        ["-c", 'sandbox_permissions =["disk-full-read-access"]'],
        # F840 sticky-wicket + operator ruling Q3: the whole -c/-p class.
        ["-c", "model_reasoning_effort=high"],
        ["--config", "x=y"],
        ["-p", "anyprofile"],
        ["-panyprofile"],
        ["--profile", "anyprofile"],
        ["--profile=anyprofile"],
        ["exec", "-s", "read-only", "true"],
        ["exec", "-c", "sandbox_mode=read-only", "true"],
    )

    def test_no_passthrough_can_restore_a_sandbox_at_any_codex_lane(self):
        """harmonic-forge#840 AC2: each of these is refused at every Codex
        lane and never execs."""
        with _FixtureTree() as tree:
            for lane in ("1", "2", "3"):
                for args in self.SANDBOX_RESTORING:
                    with self.subTest(lane=lane, args=args):
                        cell = tree.run(lane, ["--agent", "codex", "--", *args])
                        self.assertFalse(cell["launched"])
                        self.assertIn("cannot be set, removed, or contradicted", cell["stderr"])

    def test_a_prompt_word_mentioning_sandbox_mode_is_not_refused(self):
        """AC2's scope: only the flags themselves, never prose that names them."""
        allowed = (["a prompt about sandbox_mode=x and -s flags"],
                   ["mention -c and -p in prose"],
                   ["--add-dir", "/tmp/elsewhere"])
        with _FixtureTree() as tree:
            for lane in ("1", "2", "3"):
                for args in allowed:
                    with self.subTest(lane=lane, args=args):
                        cell = tree.run(lane, ["--agent", "codex", "--", *args])
                        self.assertTrue(cell["launched"], cell.get("stderr"))

    NON_INTERACTIVE = (["exec", "true"], ["e", "true"], ["exec", "resume", "--last"],
                       ["review", "--base", "main"], ["--model", "m", "exec", "true"])

    def test_non_interactive_codex_keeps_a_sandbox_at_every_lane(self):
        """harmonic-forge#840 operator ruling Q2: exec mode has no approval
        prompt, so `exec`/`e`/`review` through the launcher get the
        non-interactive sandbox (AGENT_QUEUE_SANDBOX), exactly once, wherever
        the subcommand sits. An interactive `resume` keeps no sandbox."""
        with _FixtureTree() as tree:
            for lane in ("1", "2", "3"):
                for shape in self.NON_INTERACTIVE:
                    with self.subTest(lane=lane, shape=shape):
                        cell = tree.run(lane, ["--agent", "codex", "--", *shape])
                        self.assertTrue(cell["launched"], cell.get("stderr"))
                        args = _agent_args(cell)
                        self.assertEqual(args.count("--sandbox"), 1)
                        self.assertEqual(args[args.index("--sandbox") + 1], "workspace-write")
                with self.subTest(lane=lane, shape="resume --last"):
                    args = _agent_args(tree.run(lane, ["--agent", "codex", "--", "resume", "--last"]))
                    self.assertEqual(args[args.index("--sandbox") + 1], "danger-full-access")

    @needs_trusted_lane3_policy
    def test_claude_is_not_affected_by_the_codex_sandbox_denials(self):
        """The new deny tokens belong to the codex row only: each Codex-refused
        form still launches for Claude (F840 preclose: an empty
        passthrough never exercised the deny loop)."""
        with _FixtureTree() as tree:
            for agent in ("claude",):
                for lane in ("1", "2", "3"):
                    with self.subTest(agent=agent, lane=lane):
                        cell = tree.run(lane, ["--agent", agent])
                        self.assertTrue(cell["launched"], cell.get("stderr"))
                        self.assertNotIn("--sandbox", _agent_args(cell))
                    for args in self.SANDBOX_RESTORING:
                        if args[:1] == ["exec"] or args[0].startswith("--sandbox"):
                            continue  # agent-native meaning differs; not a deny-row check
                        with self.subTest(agent=agent, lane=lane, args=args):
                            cell = tree.run(lane, ["--agent", agent, "--", *args])
                            self.assertNotIn("cannot be set, removed, or contradicted",
                                             cell.get("stderr") or "")

    def test_cross_family_reviewer_keeps_its_own_explicit_sandbox(self):
        """harmonic-forge#840 AC5: the reviewer is out of scope. Its command
        still passes its own `--sandbox`, which overrides the new config
        default, so a reviewer inside the diff it reviews cannot write to it."""
        source = (Path(__file__).resolve().parent / "cross_family_call.sh").read_text()
        self.assertIn('--sandbox "$sandbox"', source)
        # The reviewer's own values, pinned (F840 preclose: the old check
        # passed with the value flipped): read-only by default, workspace-write
        # for the probe posture, and never danger-full-access.
        self.assertIn('local sandbox="read-only"', source)
        self.assertIn('    sandbox="workspace-write"', source)
        self.assertNotIn('sandbox="danger-full-access"', source)

    def test_codex_lane3_caller_add_dir_coexists(self):
        """A caller-supplied `--add-dir` at codex:3 still launches, with BOTH
        the launcher's own testplan grant and the caller's own directory
        present -- `--add-dir` is repeatable, verified live, so it is
        injected unconditionally rather than denied (harmonic-forge#644)."""
        with _FixtureTree() as tree:
            cell = tree.run("3", ["--add-dir", "/tmp"], LANE_CLI="codex")
            self.assertTrue(cell["launched"], cell.get("stderr"))
            args = _agent_args(cell)
            add_dir_indices = [i for i, a in enumerate(args) if a == "--add-dir"]
            # testplan + lane3 TMPDIR + cymagraph (harmonic-forge#756) + caller's
            self.assertEqual(len(add_dir_indices), 4)
            values = {args[i + 1] for i in add_dir_indices}
            self.assertIn("/tmp", values)
            self.assertTrue(any(v.endswith("Harmonic_Projects/testplan") for v in values))

    @staticmethod
    def _toml_policy_lane_dir(tree, lane: str) -> Path:
        """A copied lane dir whose registry declares a `toml`-checked policy for
        codex at LANE (the retired rows' shape, harmonic-forge#1113)."""
        lane_dir = _lane_dir_in_forge(tree.root)
        _place_route_mod(lane_dir)
        for name in ("lane1", "lane2", "lane3", "_lane_args.sh",
                     "_cli_launch.sh", "_lane_cleanup.sh", "_gh_config_dir.sh",
                     "_lane_refresh.sh", "_lane_identity.sh", "_lane_forge_root.sh",
                     "lane_hookset.py", "hookset_root.py"):
            (lane_dir / name).write_text((LANE_DIR / name).read_text())
        registry = (LANE_DIR / "_agent_registry.sh").read_text()
        for old, new in (
                ('declare -A AGENT_POLICY_FLAG=(\n  [claude]="--settings"\n  [codex]=""',
                 'declare -A AGENT_POLICY_FLAG=(\n  [claude]="--settings"\n  [codex]="--test-policy"'),
                ('declare -A AGENT_POLICY_CHECK=(\n  [claude]="json-immutable"\n  [codex]="none"',
                 'declare -A AGENT_POLICY_CHECK=(\n  [claude]="json-immutable"\n  [codex]="toml"')):
            assert old in registry, old
            registry = registry.replace(old, new, 1)
        # The policy table's own slot: other tables use the same keys.
        head, table = registry.split("declare -A AGENT_LANE_POLICY=(", 1)
        slot = f'[codex:{lane}]=""'
        assert slot in table.split("\n)", 1)[0], slot
        registry = head + "declare -A AGENT_LANE_POLICY=(" + table.replace(
            slot, f'[codex:{lane}]="codex-lane{lane}.toml"', 1)
        (lane_dir / "_agent_registry.sh").write_text(registry)
        (lane_dir / "policies").mkdir()
        # A Codex launch verifies its hook registration via ../hooks.
        (tree.root / "hooks").symlink_to(LANE_DIR.parent / "hooks")
        return lane_dir

    def test_deny_mechanism_is_registry_generic(self):
        """NC7.  Fill a declared-empty slot and the deny follows, with no
        launcher change."""
        with _FixtureTree() as tree:
            lane_dir = self._toml_policy_lane_dir(tree, "3")
            (lane_dir / "policies" / "codex-lane3.toml").write_text(
                '[[rules]]\nname = "placeholder"\n')

            injected = bc.capture_cell(lane_dir, tree.main, tree.stub_bin, "3",
                                       [], env_overrides={"LANE_CLI": "codex", "HOME": str(tree.home), "HARMONIC_FORGE_ROOT": str(tree.forge)})
            self.assertTrue(injected["launched"], injected.get("stderr"))
            args = _agent_args(injected)
            self.assertIn("--test-policy", args)
            self.assertTrue(args[args.index("--test-policy") + 1].endswith("codex-lane3.toml"))

            for passthrough in (["--test-policy", "/dev/null"], ["--test-policy=/dev/null"],
                                ["--", "--test-policy", "/dev/null"]):
                with self.subTest(passthrough=passthrough):
                    denied = bc.capture_cell(lane_dir, tree.main, tree.stub_bin, "3",
                                             passthrough,
                                             env_overrides={"LANE_CLI": "codex", "HOME": str(tree.home), "HARMONIC_FORGE_ROOT": str(tree.forge)})
                    self.assertFalse(denied["launched"])
                    self.assertNotEqual(denied["returncode"], 0)

    def test_missing_policy_file_refuses_to_launch(self):
        """NC8 -- harmonic-forge#362's fail-closed guard, carried forward as a
        registry-declared precondition.  A CLI need not fail closed on its
        own: a since-retired CLI, verified live 2026-08-28, printed only a
        stderr warning for a nonexistent policy path and started unprotected."""
        with _FixtureTree() as tree:
            lane_dir = self._toml_policy_lane_dir(tree, "1")  # policies/ left empty
            cell = bc.capture_cell(lane_dir, tree.main, tree.stub_bin, "1", [],
                                   env_overrides={"LANE_CLI": "codex", "HOME": str(tree.home), "HARMONIC_FORGE_ROOT": str(tree.forge)})
            self.assertFalse(cell["launched"])
            self.assertIn("policy file missing", cell["stderr"])

    def test_invalid_policy_toml_refuses_to_launch(self):
        with _FixtureTree() as tree:
            lane_dir = self._toml_policy_lane_dir(tree, "1")
            (lane_dir / "policies" / "codex-lane1.toml").write_text(
                "this is [ not valid toml\n")
            cell = bc.capture_cell(lane_dir, tree.main, tree.stub_bin, "1", [],
                                   env_overrides={"LANE_CLI": "codex", "HOME": str(tree.home), "HARMONIC_FORGE_ROOT": str(tree.forge)})
            self.assertFalse(cell["launched"])
            self.assertIn("not valid TOML", cell["stderr"])


class ClaudeLane3Settings(unittest.TestCase):
    """harmonic-forge#878: the first Claude lane policy -- a `--settings` file
    whose only rule allows the root-owned /usr/local/libexec/hrse-gate-run
    wrapper, injected at Lane 3 alone, un-removable at every Claude lane, and
    read only from an installed copy the agent's uid cannot write (sticky-wicket
    PATCH, cluster C1b)."""

    POLICY = LANE_DIR / "policies" / "claude-lane3.json"
    INSTALLED = "/usr/local/share/hrse-gate/claude-lane3.json"

    def _copy_lane_dir(self, tree: _FixtureTree, policy_path: Path, owner: int) -> Path:
        """A lane dir whose registry points the Claude Lane 3 policy at
        `policy_path` and requires `owner` -- the only way a test can exercise
        an "installed" policy without root."""
        lane_dir = _lane_dir_in_forge(tree.root)
        _place_route_mod(lane_dir)
        _place_hook_set(lane_dir)
        for name in ("lane1", "lane2", "lane3", "_lane_args.sh",
                     "_cli_launch.sh", "_lane_cleanup.sh", "_agent_registry.sh",
                     "_gh_config_dir.sh", "_lane_refresh.sh", "_lane_identity.sh", "_lane_forge_root.sh"):
            (lane_dir / name).write_text((LANE_DIR / name).read_text())
        (lane_dir / "policies").mkdir()
        reg = lane_dir / "_agent_registry.sh"
        text = reg.read_text()
        assert text.count('[claude:3]="@instance:lane3_policy"') == 1 \
            and text.count('[claude]="0"') == 1
        reg.write_text(text.replace('[claude]="0"', f'[claude]="{owner}"'))
        # harmonic-forge#1531: the installed path now comes from instance.toml.
        self._declare_policy(tree, str(policy_path))
        return lane_dir

    @staticmethod
    def _declare_policy(tree: _FixtureTree, value: str) -> None:
        toml = tree.instance_toml
        text = toml.read_text()
        assert text.count(f'lane3_policy = "{bc.LANE3_POLICY}"') == 1
        toml.write_text(text.replace(f'lane3_policy = "{bc.LANE3_POLICY}"',
                                     f'lane3_policy = "{value}"'))

    def _install(self, tree: _FixtureTree, content: str, mode: int = 0o444,
                 dir_mode: int = 0o755, manifest_sha: str | None = None) -> Path:
        d = tree.root / "installed"
        d.mkdir()
        f = d / "claude-lane3.json"
        f.write_text(content)
        f.chmod(mode)
        m = d / "manifest.json"
        digest = manifest_sha if manifest_sha is not None else \
            __import__("hashlib").sha256(content.encode()).hexdigest()
        m.write_text(json.dumps({"policy_sha256": digest}))
        m.chmod(0o444)
        d.chmod(dir_mode)
        return f

    def _run(self, tree, lane_dir, lane="3"):
        return bc.capture_cell(lane_dir, tree.main, tree.stub_bin, lane, [],
                               env_overrides={"LANE_CLI": "claude", "HOME": str(tree.home), "HARMONIC_FORGE_ROOT": str(tree.forge)})

    EXTRA_ASK = "WebFetch"

    @classmethod
    def _policy_with_extra_ask(cls) -> tuple[str, dict]:
        """The committed policy plus one unrelated ask rule, and the
        permissions a Lane 3 launch carries for it: the set's `REPL` first,
        then the policy's ask entries, every other list as the policy holds
        it (cross-family finding 3, harmonic-forge#1643)."""
        policy = json.loads(cls.POLICY.read_text())
        perms = policy.setdefault("permissions", {})
        perms["ask"] = list(perms.get("ask", [])) + [cls.EXTRA_ASK]
        ask = ["REPL"] + [e for e in perms["ask"] if e != "REPL"]
        return json.dumps(policy), {**perms, "ask": ask}

    def test_only_lane3_gets_the_installed_claude_policy(self):
        """harmonic-forge#1307: every Claude lane now carries one `--settings`
        holding the Forge lane hook set; only Lane 3's also holds the policy's
        `permissions`, unioned with the set's `ask` (harmonic-forge#1643)."""
        text, policy_permissions = self._policy_with_extra_ask()
        with _FixtureTree() as tree:
            policy = self._install(tree, text)
            lane_dir = self._copy_lane_dir(tree, policy, os.getuid())
            for lane in ("1", "2"):
                with self.subTest(lane=lane):
                    cell = self._run(tree, lane_dir, lane)
                    self.assertTrue(cell["launched"], cell.get("stderr"))
                    self.assertEqual(_agent_args(cell).count("--settings"), 1)
                    self.assertEqual(_settings_value(cell)["permissions"], {"ask": ["REPL"]})
            cell = self._run(tree, lane_dir)
            self.assertTrue(cell["launched"], cell.get("stderr"))
            args = _agent_args(cell)
            self.assertEqual(args.count("--settings"), 1)
            self.assertEqual(_settings_value(cell)["permissions"], policy_permissions)

    def test_the_registry_defers_to_instance_toml(self):
        """C1b, harmonic-forge#1531: the registry names instance.toml, never the
        repo copy any session can edit; the operator's value is the installed path."""
        text = (LANE_DIR / "_agent_registry.sh").read_text()
        self.assertIn('[claude:3]="@instance:lane3_policy"', text)
        self.assertEqual(bc.LANE3_POLICY, self.INSTALLED)

    @staticmethod
    def _set_policy_line(tree: _FixtureTree, value: str) -> None:
        import re as _re  # noqa: PLC0415
        toml = tree.instance_toml
        line = f'lane3_policy = "{value}"'
        toml.write_text(_re.sub(r'(?m)^lane3_policy = ".*"$', lambda _m: line,
                                toml.read_text()))

    def test_a_relative_or_symlinked_lane3_policy_refuses(self):
        """harmonic-forge#1531: a user-chosen path is refused when it is relative
        or carries a control character. A symlinked ancestor is resolved, not
        refused (sticky-wicket PATCH 2: Silverblue's /usr/local is a root-owned
        system symlink): the checks run on the resolved hops, and the policy
        reaches the session's `--settings`."""
        text, policy_permissions = self._policy_with_extra_ask()
        with _FixtureTree() as tree:
            policy = self._install(tree, text)
            lane_dir = self._copy_lane_dir(tree, policy, os.getuid())
            # A symlink ABOVE the policy's own directory: the lstats on the
            # resolved file, its directory and the manifest all see real entries.
            link = tree.root / "linked-root"
            link.symlink_to(tree.root)
            via_link = link / policy.parent.name / policy.name
            with self.subTest(why="symlinked ancestor"):
                self._set_policy_line(tree, str(via_link))
                cell = self._run(tree, lane_dir)
                self.assertTrue(cell["launched"], cell.get("stderr"))
                self.assertEqual(_settings_value(cell)["permissions"], policy_permissions)
            # Pitch N2: the configured path's LAST component is a symlink, in
            # another directory, beside a DECOY manifest whose digest matches
            # nothing. The checks and the launch must both use the resolved
            # target and the manifest beside it: checking the link itself
            # refuses (S_ISLNK), and reading the decoy refuses on the digest.
            link_dir = tree.root / "link-dir"
            link_dir.mkdir()
            (link_dir / "manifest.json").write_text(json.dumps({"policy_sha256": "0" * 64}))
            final_link = link_dir / policy.name
            final_link.symlink_to(policy)
            with self.subTest(why="final-component symlink beside a decoy manifest"):
                self._set_policy_line(tree, str(final_link))
                cell = self._run(tree, lane_dir)
                self.assertTrue(cell["launched"], cell.get("stderr"))
                self.assertEqual(_settings_value(cell)["permissions"], policy_permissions)
            # A NUL escape: `instance.py get` would cut it at the NUL into another
            # path, so it must refuse the launch (sticky-wicket PATCH).
            for value, why in (("relative/claude-lane3.json", "relative"),
                               (f"{policy}\\u0000suffix", "control character")):
                with self.subTest(why=why):
                    self._set_policy_line(tree, value)
                    cell = self._run(tree, lane_dir)
                    self.assertFalse(cell["launched"], why)

    def test_a_refused_policy_names_the_resolved_hop(self):
        """Sticky-wicket PATCH 2: a refusal names the hop that failed, on the
        resolved path, not the old catch-all with its stderr discarded."""
        with _FixtureTree() as tree:
            policy = self._install(tree, self.POLICY.read_text())
            lane_dir = self._copy_lane_dir(tree, policy, os.getuid() + 1)
            link = tree.root / "linked-root"
            link.symlink_to(tree.root)
            self._set_policy_line(tree, str(link / policy.parent.name / policy.name))
            cell = self._run(tree, lane_dir)
            self.assertFalse(cell["launched"])
            self.assertIn(f"lane3: {policy.resolve()} must be owned by uid {os.getuid() + 1}",
                          cell["stderr"])

    def test_an_absent_lane3_policy_key_launches_and_says_so(self):
        """Sticky-wicket PATCH 2: no `lane3_policy` in instance.toml is its own
        state, announced, never silent."""
        import re as _re  # noqa: PLC0415
        with _FixtureTree() as tree:
            toml = tree.instance_toml
            toml.write_text(_re.sub(r'(?m)^lane3_policy = ".*"\n', "", toml.read_text()))
            self.assertNotIn("lane3_policy", toml.read_text())
            cell = tree.run("3", [], LANE_CLI="claude")
            self.assertTrue(cell["launched"], cell.get("stderr"))
            self.assertEqual(_settings_value(cell)["permissions"], {"ask": ["REPL"]})
            self.assertIn("instance.toml sets no lane3_policy", cell["stderr"])

    def test_a_caller_cannot_replace_the_lane3_settings(self):
        """`--settings` is single-valued, so a caller's own would replace the
        Lane 3 policy -- and at Lanes 1 and 2 it is the one passthrough that
        could hand a session the same allow rule from an untracked file."""
        with _FixtureTree() as tree:
            for lane in ("1", "2", "3"):
                for form in (["--settings", "/dev/null"], ["--settings=/dev/null"],
                             ["--", "--settings", "/dev/null"]):
                    with self.subTest(lane=lane, form=form):
                        cell = tree.run(lane, form, LANE_CLI="claude")
                        self.assertFalse(cell["launched"])
                        self.assertIn("cannot be set, removed, or contradicted",
                                      cell["stderr"])

    def test_the_policy_carries_exactly_the_one_absolute_allow_rule(self):
        """AC3 and C1a: one rule, naming an absolute path under
        /usr/local/libexec/ -- a relative or wildcard command specifier names
        whatever file the agent's cwd supplies."""
        self.assertEqual(json.loads(self.POLICY.read_text()), {
            "permissions": {"allow": ["Bash(/usr/local/libexec/hrse-gate-run:*)"]},
        })

    def test_an_uninstalled_policy_launches_without_it(self):
        """A widening policy's absence is the safe direction: no allow rule,
        the classifier keeps prompting."""
        with _FixtureTree() as tree:
            lane_dir = self._copy_lane_dir(tree, tree.root / "nowhere" / "p.json", os.getuid())
            cell = self._run(tree, lane_dir)
            self.assertTrue(cell["launched"], cell.get("stderr"))
            # harmonic-forge#1307: the set still arrives, with no allow rule.
            self.assertEqual(_settings_value(cell)["permissions"], {"ask": ["REPL"]})
            self.assertIn("not installed", cell["stderr"])

    def test_a_policy_the_agent_could_widen_refuses_to_launch(self):
        cases = {
            "group-writable file": dict(mode=0o664),
            "other-writable file": dict(mode=0o646),
            "writable directory": dict(dir_mode=0o777),
        }
        for name, kw in cases.items():
            with self.subTest(name), _FixtureTree() as tree:
                policy = self._install(tree, self.POLICY.read_text(), **kw)
                cell = self._run(tree, self._copy_lane_dir(tree, policy, os.getuid()))
                self.assertFalse(cell["launched"])
                self.assertIn("not group/other-writable", cell["stderr"])
                self.assertIn("Lane 3 policy refused", cell["stderr"])

    def test_a_policy_not_owned_by_the_required_uid_refuses_to_launch(self):
        with _FixtureTree() as tree:
            policy = self._install(tree, self.POLICY.read_text())
            cell = self._run(tree, self._copy_lane_dir(tree, policy, os.getuid() + 1))
            self.assertFalse(cell["launched"])
            self.assertIn(f"must be owned by uid {os.getuid() + 1}", cell["stderr"])

    def test_a_policy_not_matching_the_manifest_digest_refuses(self):
        """Item 8: the installed policy is checked against the reviewed digest,
        so a stale or edited copy (even a root-owned one) refuses."""
        with _FixtureTree() as tree:
            policy = self._install(tree, self.POLICY.read_text(), manifest_sha="0" * 64)
            cell = self._run(tree, self._copy_lane_dir(tree, policy, os.getuid()))
            self.assertFalse(cell["launched"])
            self.assertIn("policy_sha256", cell["stderr"])

    def test_the_check_holds_with_python_optimizations_on(self):
        """Item 6: no assert statements for PYTHONOPTIMIZE to delete."""
        with _FixtureTree() as tree:
            policy = self._install(tree, self.POLICY.read_text(), mode=0o666)
            lane_dir = self._copy_lane_dir(tree, policy, os.getuid())
            cell = bc.capture_cell(lane_dir, tree.main, tree.stub_bin, "3", [],
                                   env_overrides={"LANE_CLI": "claude", "HOME": str(tree.home),
                                                  "HARMONIC_FORGE_ROOT": str(tree.forge), "PYTHONOPTIMIZE": "2"})
            self.assertFalse(cell["launched"])

    def test_an_invalid_installed_policy_refuses_to_launch(self):
        for content, reason in (('{"permissions": ', "does not parse as JSON"),
                                ("[]", "is not a JSON object")):
            with self.subTest(content=content), _FixtureTree() as tree:
                policy = self._install(tree, content)
                cell = self._run(tree, self._copy_lane_dir(tree, policy, os.getuid()))
                self.assertFalse(cell["launched"])
                self.assertIn(f"{policy} {reason}", cell["stderr"])


# ---------------------------------------------------------------------------
# TC6 / TC7 -- lane3 is check-only
# ---------------------------------------------------------------------------
class Lane3RefreshesAtLaunch(unittest.TestCase):
    """harmonic-forge#761, replacing #322 AC5's check-only design by operator
    ruling (2026-09-26): lane3 brings its worktree to origin/main and relinks
    backend/.env at launch, and RECORDS the outcome, so a repaired
    precondition stays distinguishable from one that never needed repair.
    It still refuses when the remote state cannot be determined, or when a
    checkout would carry tracked changes."""

    REFRESH_KEYS = "LANE_REFRESH_STATUS,LANE_REFRESH_FROM,LANE_REFRESH_TO,LANE_REFRESH_ENV"

    @staticmethod
    def _advance_origin(tree: _FixtureTree) -> str:
        """Move origin/main ahead of the lane3 worktree, from INSIDE the
        fixture repo.  The remote tip therefore exists in the local object
        store, which exercises the ancestry stage of the check."""
        (tree.main / "NEW.md").write_text("advanced\n")
        subprocess.run(["git", "add", "NEW.md"], cwd=tree.main, check=True,
                       capture_output=True)
        subprocess.run(["git", "commit", "-q", "-m", "advance"], cwd=tree.main,
                       check=True, capture_output=True)
        subprocess.run(["git", "push", "-q", "origin", "main"], cwd=tree.main,
                       check=True, capture_output=True)
        return subprocess.run(["git", "rev-parse", "HEAD"], cwd=tree.main,
                              check=True, capture_output=True,
                              text=True).stdout.strip()

    @staticmethod
    def _advance_origin_from_elsewhere(tree: _FixtureTree) -> str:
        """Move origin/main ahead from a SEPARATE clone, so the new tip is not
        in the fixture repo's object store at all.

        This is the condition the old code could never observe, because it
        fetched the object before comparing -- and it is the one DJC3's stage 1
        exists for: `git cat-file -e` on a tip we have never fetched is
        unambiguous staleness, with no ancestry math available.
        """
        origin = tree.root / "github.com" / "vitalharmony" / "harmonic-forge.git"
        other = tree.root / "other-clone"
        subprocess.run(["git", "clone", "-q", str(origin), str(other)],
                       check=True, capture_output=True)
        subprocess.run(["git", "config", "user.email", "o@example.invalid"],
                       cwd=other, check=True, capture_output=True)
        subprocess.run(["git", "config", "user.name", "Other"], cwd=other,
                       check=True, capture_output=True)
        (other / "ELSEWHERE.md").write_text("from another clone\n")
        subprocess.run(["git", "add", "ELSEWHERE.md"], cwd=other, check=True,
                       capture_output=True)
        subprocess.run(["git", "commit", "-q", "-m", "elsewhere"], cwd=other,
                       check=True, capture_output=True)
        subprocess.run(["git", "push", "-q", "origin", "main"], cwd=other,
                       check=True, capture_output=True)
        return subprocess.run(["git", "rev-parse", "HEAD"], cwd=other,
                              check=True, capture_output=True,
                              text=True).stdout.strip()

    def _run3(self, tree, args=()):
        return tree.run("3", list(args), LANE_CLI="claude",
                        LANE_CAPTURE_EXTRA_ENV=self.REFRESH_KEYS,
                        LANE_REFRESH_LOG_DIR=str(tree.root / "refresh-log"))

    @staticmethod
    def _head(path):
        return subprocess.run(["git", "rev-parse", "HEAD"], cwd=path,
                              check=True, capture_output=True,
                              text=True).stdout.strip()

    @needs_trusted_lane3_policy
    def test_lane3_updates_a_stale_worktree_and_records_it(self):
        """TC1 (lane3 path) and AC4."""
        with _FixtureTree() as tree:
            before = self._head(tree.lane3)
            remote_sha = self._advance_origin(tree)
            cell = self._run3(tree)
            self.assertTrue(cell["launched"], cell.get("stderr"))
            self.assertEqual(self._head(tree.lane3), remote_sha)
            env = cell["extra_env"]
            self.assertEqual(env["LANE_REFRESH_STATUS"], "updated")
            self.assertEqual(env["LANE_REFRESH_FROM"], before)
            self.assertEqual(env["LANE_REFRESH_TO"], remote_sha)
            self.assertIn("updated at launch", cell["stderr"])
            log = (tree.root / "refresh-log" / "refresh.log").read_text().splitlines()
            self.assertEqual(len(log), 1)
            self.assertIn("\tupdated\t", log[0])

    @needs_trusted_lane3_policy
    def test_lane3_fetches_a_tip_it_has_never_seen(self):
        """The old check could only refuse here; the tip is fetched now."""
        with _FixtureTree() as tree:
            remote_sha = self._advance_origin_from_elsewhere(tree)
            cell = self._run3(tree)
            self.assertTrue(cell["launched"], cell.get("stderr"))
            self.assertEqual(self._head(tree.lane3), remote_sha)
            self.assertEqual(cell["extra_env"]["LANE_REFRESH_STATUS"], "updated")

    def test_lane3_refuses_on_tracked_changes_and_moves_nothing(self):
        """TC2 (lane3 path)."""
        with _FixtureTree() as tree:
            before = self._head(tree.lane3)
            self._advance_origin(tree)
            (tree.lane3 / "README.md").write_text("locally modified\n")
            cell = self._run3(tree)
            self.assertFalse(cell["launched"])
            self.assertIn("tracked changes", cell["stderr"])
            self.assertIn("README.md", cell["stderr"])
            self.assertEqual(self._head(tree.lane3), before)

    @needs_trusted_lane3_policy
    def test_an_untracked_backend_env_alone_never_blocks(self):
        with _FixtureTree(with_backend_env=True) as tree:
            self._advance_origin(tree)
            _drift_lane3_env(tree)
            cell = self._run3(tree)
            self.assertTrue(cell["launched"], cell.get("stderr"))

    @needs_trusted_lane3_policy
    def test_lane3_leaves_a_worktree_ahead_of_origin_alone(self):
        """TC8: HEAD already contains the remote tip (a gate on a Lane 2
        branch) records `current` and does not move."""
        with _FixtureTree() as tree:
            (tree.lane3 / "AHEAD.md").write_text("ahead\n")
            for cmd in (["git", "add", "AHEAD.md"],
                        ["git", "-c", "user.email=a@example.invalid",
                         "-c", "user.name=A", "commit", "-q", "-m", "ahead"]):
                subprocess.run(cmd, cwd=tree.lane3, check=True, capture_output=True)
            ahead = self._head(tree.lane3)
            cell = self._run3(tree)
            self.assertTrue(cell["launched"], cell.get("stderr"))
            self.assertEqual(self._head(tree.lane3), ahead)
            self.assertEqual(cell["extra_env"]["LANE_REFRESH_STATUS"], "current")

    @needs_trusted_lane3_policy
    def test_lane3_escape_hatch_skips_the_update(self):
        """TC5."""
        with _FixtureTree() as tree:
            before = self._head(tree.lane3)
            self._advance_origin(tree)
            cell = self._run3(tree, ["--ack-stale", "gating PR #123's branch"])
            self.assertTrue(cell["launched"], cell.get("stderr"))
            self.assertIn("staleness acknowledged", cell["stderr"])
            self.assertEqual(self._head(tree.lane3), before)
            self.assertEqual(cell["extra_env"]["LANE_REFRESH_STATUS"], "ack-stale")

    def test_lane3_escape_hatch_rejects_an_empty_reason(self):
        """Following HRSE2/scripts/l1_post.py:810's --ack-overlap precedent and
        its test_empty_ack_overlap_reason_is_rejected_at_the_cli: an escape
        hatch that accepts an empty justification is not an escape hatch."""
        with _FixtureTree() as tree:
            self._advance_origin(tree)
            for args in (["--ack-stale", ""], ["--ack-stale="]):
                with self.subTest(args=args):
                    cell = tree.run("3", args, LANE_CLI="claude")
                    self.assertFalse(cell["launched"])
                    self.assertIn("non-empty reason", cell["stderr"])

    @needs_trusted_lane3_policy
    def test_lane3_starts_when_current(self):
        with _FixtureTree() as tree:
            cell = self._run3(tree)
            self.assertTrue(cell["launched"], cell.get("stderr"))
            self.assertEqual(cell["extra_env"]["LANE_REFRESH_STATUS"], "current")

    def test_lane3_refuses_when_the_remote_cannot_be_reached(self):
        """TC4 (lane3 path).  'Cannot determine' is treated as drift, not as
        its absence."""
        with _FixtureTree() as tree:
            subprocess.run(["git", "remote", "set-url", "origin",
                            str(tree.root / "gone" / "github.com" / "vitalharmony" / "harmonic-forge.git")],
                           cwd=tree.main, check=True, capture_output=True)
            cell = self._run3(tree)
            self.assertFalse(cell["launched"])
            self.assertIn("cannot determine", cell["stderr"])

    def test_the_refresh_uses_the_fully_qualified_ref(self):
        """NC4.  `git ls-remote origin main` returns two lines on a real repo
        (refs/heads/main and refs/remotes/origin/main); the qualified form
        returns exactly one."""
        source = _code_only(LANE_DIR / "_lane_refresh.sh")
        self.assertIn("ls-remote origin refs/heads/main", source)
        self.assertNotIn("ls-remote origin main", source)

    def test_nothing_reads_the_stale_remote_tracking_ref(self):
        """NC2.  The update target is the SHA ls-remote returned, never the
        local remote-tracking ref."""
        for name in ("lane3", "_lane_refresh.sh"):
            with self.subTest(file=name):
                self.assertNotIn("rev-parse origin/main",
                                 _code_only(LANE_DIR / name))

    def test_no_launcher_pulls_resets_or_pushes(self):
        """AC8: the only mutations are the recorded checkout and the .env
        relink."""
        for name in ("lane1", "lane2", "lane3", "_lane_refresh.sh"):
            source = _code_only(LANE_DIR / name)
            for mutation in ("git pull", "git reset", "git push", "reset --hard"):
                with self.subTest(file=name, mutation=mutation):
                    self.assertNotIn(mutation, source)

    @needs_trusted_lane3_policy
    def test_lane3_relinks_a_drifted_env_and_records_it(self):
        """TC12, AC6."""
        with _FixtureTree(with_backend_env=True) as tree:
            _drift_lane3_env(tree)
            cell = self._run3(tree)
            self.assertTrue(cell["launched"], cell.get("stderr"))
            link = tree.lane3 / "backend" / ".env"
            self.assertTrue(link.is_symlink())
            self.assertEqual(link.resolve(), (tree.main / "backend" / ".env").resolve())
            self.assertEqual(cell["extra_env"]["LANE_REFRESH_ENV"], "relinked")

    @needs_trusted_lane3_policy
    def test_ack_stale_still_relinks_the_env(self):
        """--ack-stale skips only the checkout; backend/.env has no
        legitimate per-worktree divergence."""
        with _FixtureTree(with_backend_env=True) as tree:
            _drift_lane3_env(tree)
            cell = self._run3(tree, ["--ack-stale", "deliberate"])
            self.assertTrue(cell["launched"], cell.get("stderr"))
            self.assertTrue((tree.lane3 / "backend" / ".env").is_symlink())
            self.assertEqual(cell["extra_env"]["LANE_REFRESH_ENV"], "relinked")

    @needs_trusted_lane3_policy
    def test_lane3_records_a_correct_env_link_as_ok(self):
        with _FixtureTree(with_backend_env=True) as tree:
            (tree.lane3 / "backend").mkdir()
            (tree.lane3 / "backend" / ".env").symlink_to(
                tree.main / "backend" / ".env")
            cell = self._run3(tree)
            self.assertTrue(cell["launched"], cell.get("stderr"))
            self.assertEqual(cell["extra_env"]["LANE_REFRESH_ENV"], "ok")


class Lane3Provision(unittest.TestCase):
    """The two mutations lane3 gave up, and nothing else."""

    @needs_trusted_lane3_policy
    def test_provision_repairs_staleness_and_the_env_symlink(self):
        with _FixtureTree(with_backend_env=True) as tree:
            _drift_lane3_env(tree)
            Lane3RefreshesAtLaunch._advance_origin(tree)

            proc = tree.run_script("lane3-provision")
            self.assertEqual(proc.returncode, 0, proc.stderr)
            self.assertTrue((tree.lane3 / "backend" / ".env").is_symlink())

            # And lane3 now starts, which is the whole contract between them.
            cell = tree.run("3", [], LANE_CLI="claude")
            self.assertTrue(cell["launched"], cell.get("stderr"))

    def test_provision_refuses_to_clobber_uncommitted_work(self):
        with _FixtureTree() as tree:
            Lane3RefreshesAtLaunch._advance_origin(tree)
            (tree.lane3 / "README.md").write_text("locally modified\n")
            proc = tree.run_script("lane3-provision")
            self.assertNotEqual(proc.returncode, 0)
            self.assertIn("uncommitted changes", proc.stderr)

    def test_provision_is_not_a_flag_on_lane3(self):
        """DJC2.  A flag means the same script both mutates and does not,
        decided by an argument -- which reintroduces the hazard AC5 removes the
        moment the flag reaches an alias or muscle memory."""
        self.assertNotIn("--provision", _code_only(LANE_DIR / "lane3"))


# ---------------------------------------------------------------------------
# harmonic-forge#665 -- launch-default model and effort
# ---------------------------------------------------------------------------
def _flag_values(args: list[str], flag: str) -> list[str]:
    """Every value given for `flag`, in spaced or `=` form."""
    values = []
    for i, arg in enumerate(args):
        if arg == flag and i + 1 < len(args):
            values.append(args[i + 1])
        elif arg.startswith(flag + "="):
            values.append(arg[len(flag) + 1:])
    return values


class LaunchDefaultModelAndEffort(unittest.TestCase):
    #: Operator ruling 2026-11-09 (harmonic-forge#1325).
    DEFAULTS = {"1": ("opus", "medium"), "2": ("sonnet", "medium"), "3": ("sonnet", "medium")}

    @needs_trusted_lane3_policy
    def test_clean_env_injects_each_lanes_own_defaults(self):
        """TC1 / AC1."""
        with _FixtureTree() as tree:
            for lane in ("1", "2", "3"):
                with self.subTest(lane=lane):
                    cell = tree.run(lane, [], LANE_CLI="claude")
                    self.assertTrue(cell["launched"], cell.get("stderr"))
                    args = _agent_args(cell)
                    model, effort = self.DEFAULTS[lane]
                    self.assertEqual(_flag_values(args, "--model"), [model])
                    self.assertEqual(_flag_values(args, "--effort"), [effort])

    @needs_trusted_lane3_policy
    def test_env_wins_over_the_default_and_a_flag_wins_over_both(self):
        """harmonic-forge#1325 AC2, at each lane."""
        env = {"LANE_DEFAULT_MODEL": "haiku", "LANE_DEFAULT_EFFORT": "low"}
        with _FixtureTree() as tree:
            for lane in self.DEFAULTS:
                for argv, model, effort in (([], "haiku", "low"),
                                            (["--model", "fable", "--effort=max"], "fable", "max")):
                    with self.subTest(lane=lane, argv=argv):
                        cell = tree.run(lane, argv, LANE_CLI="claude", **env)
                        self.assertTrue(cell["launched"], cell.get("stderr"))
                        args = _agent_args(cell)
                        self.assertEqual(_flag_values(args, "--model"), [model])
                        self.assertEqual(_flag_values(args, "--effort"), [effort])

    def test_env_sets_model_and_effort(self):
        """TC2 / AC2."""
        with _FixtureTree() as tree:
            cell = tree.run("1", [], LANE_CLI="claude",
                            LANE_DEFAULT_MODEL="opus", LANE_DEFAULT_EFFORT="low")
            self.assertTrue(cell["launched"], cell.get("stderr"))
            args = _agent_args(cell)
            self.assertEqual(_flag_values(args, "--model"), ["opus"])
            self.assertEqual(_flag_values(args, "--effort"), ["low"])

    @needs_trusted_lane3_policy
    def test_passthrough_suppresses_injection_in_every_form(self):
        """TC3 / TC4 / AC2: spaced and `=` forms, at Lane 2 and Lane 3, and
        with native args after a bare `--` (which _lane_args.sh consumes)."""
        cases = [
            ("2", ["--model", "fable"], "--model", ["fable"]),
            ("2", ["--model=fable"], "--model", ["fable"]),
            ("3", ["--model", "fable"], "--model", ["fable"]),
            ("3", ["--model=fable"], "--model", ["fable"]),
            ("2", ["--effort", "max"], "--effort", ["max"]),
            ("3", ["--effort=high"], "--effort", ["high"]),
            ("3", ["--", "--effort", "high"], "--effort", ["high"]),
        ]
        with _FixtureTree() as tree:
            for lane, argv, flag, expected in cases:
                with self.subTest(lane=lane, argv=argv):
                    cell = tree.run(lane, argv, LANE_CLI="claude",
                                    LANE_DEFAULT_MODEL="opus",
                                    LANE_DEFAULT_EFFORT="low")
                    self.assertTrue(cell["launched"], cell.get("stderr"))
                    self.assertEqual(_flag_values(_agent_args(cell), flag),
                                     expected)

    def test_empty_passthrough_value_falls_back_to_the_default(self):
        """Operator ruling 2026-09-15: an empty value means "not given",
        so the lane's defaults apply."""
        cases = [["--model="], ["--model", ""], ["--effort="],
                 ["--effort", ""], ["--model=", "--effort", ""]]
        with _FixtureTree() as tree:
            for argv in cases:
                with self.subTest(argv=argv):
                    cell = tree.run("2", argv, LANE_CLI="claude")
                    self.assertTrue(cell["launched"], cell.get("stderr"))
                    args = _agent_args(cell)
                    self.assertEqual(_flag_values(args, "--model"), ["sonnet"])
                    self.assertEqual(_flag_values(args, "--effort"), ["medium"])
                    self.assertNotIn("", args)

    def test_empty_env_values_fall_back_to_the_default(self):
        with _FixtureTree() as tree:
            cell = tree.run("2", [], LANE_CLI="claude", LANE_DEFAULT_MODEL="",
                            LANE_DEFAULT_EFFORT="")
            self.assertTrue(cell["launched"], cell.get("stderr"))
            args = _agent_args(cell)
            self.assertEqual(_flag_values(args, "--model"), ["sonnet"])
            self.assertEqual(_flag_values(args, "--effort"), ["medium"])

    def test_lane_model_is_never_converted_into_a_launch_flag(self):
        """TC5 / AC3: LANE_MODEL is the tier hooks' bypass, not a model choice."""
        with _FixtureTree() as tree:
            cell = tree.run("2", [], LANE_CLI="claude", LANE_MODEL="opus")
            self.assertTrue(cell["launched"], cell.get("stderr"))
            self.assertEqual(_flag_values(_agent_args(cell), "--model"),
                             ["sonnet"])

    REFUSED = ("CLAUDE_CODE_EFFORT_LEVEL", "ANTHROPIC_MODEL",
               "ANTHROPIC_DEFAULT_OPUS_MODEL", "ANTHROPIC_DEFAULT_SONNET_MODEL",
               "ANTHROPIC_DEFAULT_FABLE_MODEL", "ANTHROPIC_DEFAULT_HAIKU_MODEL")

    def test_contradicting_env_refuses_and_names_the_variable(self):
        """TC6 / AC4: the error LEADS with the variable that was set."""
        with _FixtureTree() as tree:
            for var in self.REFUSED:
                with self.subTest(var=var):
                    cell = tree.run("2", [], LANE_CLI="claude", **{var: "x"})
                    self.assertFalse(cell["launched"])
                    self.assertNotEqual(cell["returncode"], 0)
                    self.assertTrue(cell["stderr"].startswith(f"lane2: {var} is set"),
                                    cell["stderr"])

    def test_contradicting_settings_env_refuses(self):
        """A settings `env` block reaches the session like the shell does."""
        with _FixtureTree() as tree:
            for where in ("user", "project", "project-local"):
                for var in ("ANTHROPIC_MODEL", "CLAUDE_CODE_EFFORT_LEVEL",
                            "ANTHROPIC_DEFAULT_OPUS_MODEL"):
                    with self.subTest(where=where, var=var):
                        path = {
                            "user": tree.home / ".claude" / "settings.json",
                            "project": tree.lane2 / ".claude" / "settings.json",
                            "project-local": tree.lane2 / ".claude" / "settings.local.json",
                        }[where]
                        path.parent.mkdir(parents=True, exist_ok=True)
                        path.write_text(json.dumps({"env": {var: "x"}}))
                        try:
                            cell = tree.run("2", [], LANE_CLI="claude")
                        finally:
                            path.unlink()
                        self.assertFalse(cell["launched"])
                        self.assertTrue(
                            cell["stderr"].startswith(f"lane2: {var} in {path}"),
                            cell["stderr"])

    def test_allowlisted_user_settings_env_still_launches(self):
        """harmonic-forge#1307: the user block may carry the allowlisted keys."""
        with _FixtureTree() as tree:
            path = tree.home / ".claude" / "settings.json"
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_text(json.dumps({"env": {"CLAUDE_CODE_DISABLE_FEEDBACK_SURVEY": "1",
                                                "CLAUDE_CODE_ENABLE_TODO_TOOLS": "1"}}))
            cell = tree.run("2", [], LANE_CLI="claude")
            self.assertTrue(cell["launched"], cell.get("stderr"))

    def test_an_empty_model_value_in_settings_env_now_refuses(self):
        """An empty value no longer passes: the block is deny-by-default by
        key, whatever the value (harmonic-forge#1307 rescope)."""
        with _FixtureTree() as tree:
            path = tree.home / ".claude" / "settings.json"
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_text(json.dumps({"env": {"ANTHROPIC_MODEL": ""}}))
            cell = tree.run("2", [], LANE_CLI="claude")
            self.assertFalse(cell["launched"])
            self.assertIn(f"ANTHROPIC_MODEL in {path}", cell["stderr"])

    def test_invalid_effort_refuses_to_launch(self):
        """Exact match against ONE level: typos, fragments and runs of valid
        levels are all refused."""
        with _FixtureTree() as tree:
            for value in ("lwo", "igh", "low medium", "high xhigh", " low"):
                with self.subTest(value=value):
                    cell = tree.run("2", [], LANE_CLI="claude",
                                    LANE_DEFAULT_EFFORT=value)
                    self.assertFalse(cell["launched"])
                    self.assertIn("not an effort level", cell["stderr"])

    def test_every_valid_effort_level_launches(self):
        with _FixtureTree() as tree:
            for value in ("low", "medium", "high", "xhigh", "max"):
                with self.subTest(value=value):
                    cell = tree.run("2", [], LANE_CLI="claude",
                                    LANE_DEFAULT_EFFORT=value)
                    self.assertTrue(cell["launched"], cell.get("stderr"))
                    self.assertEqual(
                        _flag_values(_agent_args(cell), "--effort"), [value])

    def test_codex_gets_no_model_or_effort_and_is_not_refused(self):
        """TC7 / AC5: the refusal and injection are claude-only declarations."""
        with _FixtureTree() as tree:
            for agent in ("codex",):
                with self.subTest(agent=agent):
                    cell = tree.run("2", [], LANE_CLI=agent,
                                    LANE_DEFAULT_MODEL="opus",
                                    LANE_DEFAULT_EFFORT="low",
                                    **{var: "x" for var in self.REFUSED})
                    self.assertTrue(cell["launched"], cell.get("stderr"))
                    args = _agent_args(cell)
                    self.assertNotIn("--model", args)
                    self.assertNotIn("--effort", args)


# ---------------------------------------------------------------------------
# harmonic-forge#754 -- Codex runs in-process, so LANE reaches its commands
# ---------------------------------------------------------------------------
class CodexSessionFlags(unittest.TestCase):
    """Codex 0.157's TUI hands tool execution to a shared app-server daemon
    that never saw LANE. The launcher injects `--no-daemon` at every lane, and
    refuses the passthrough that would undo it. The LIVE proof (AC1/AC3) is in
    the issue's PR -- these assert the launch tuple the canary relied on."""

    SHAPES = ([], ["hi"], ["resume", "--last"], ["exec", "printenv LANE"])

    def test_codex_gets_no_daemon_at_every_lane_before_any_subcommand(self):
        with _FixtureTree() as tree:
            for lane in ("1", "2", "3"):
                for shape in self.SHAPES:
                    with self.subTest(lane=lane, shape=shape):
                        cell = tree.run(lane, ["--agent", "codex", "--", *shape])
                        self.assertTrue(cell["launched"], cell.get("stderr"))
                        args = _agent_args(cell)
                        self.assertEqual(args.count("--no-daemon"), 1, args)
                        # Top-level flag: must precede the caller's args, or
                        # clap rejects it after `exec` (verified live).
                        self.assertEqual(args[len(args) - len(shape):], shape)
                        self.assertLess(args.index("--no-daemon"),
                                        len(args) - len(shape))

    @needs_trusted_lane3_policy
    def test_other_agents_get_no_session_flag(self):
        with _FixtureTree() as tree:
            for lane in ("1", "2", "3"):
                for agent in ("claude",):
                    with self.subTest(lane=lane, agent=agent):
                        cell = tree.run(lane, ["--agent", agent])
                        self.assertTrue(cell["launched"], cell.get("stderr"))
                        self.assertNotIn("--no-daemon", _agent_args(cell))

    def test_passthrough_that_would_reach_a_daemon_is_refused(self):
        refused = (["--no-daemon"], ["--remote", "unix://"],
                   ["--remote=ws://127.0.0.1:1"], ["--", "--remote", "unix://"])
        with _FixtureTree() as tree:
            for lane in ("1", "2", "3"):
                for args in refused:
                    with self.subTest(lane=lane, args=args):
                        passthrough = args if args[0] == "--" else ["--", *args]
                        cell = tree.run(lane, ["--agent", "codex", *passthrough])
                        self.assertFalse(cell["launched"])
                        self.assertIn("cannot be set, removed, or contradicted",
                                      cell["stderr"])

    def test_session_flags_are_a_required_registry_attribute(self):
        """NC5: an agent missing the declaration is a launch refusal, never an
        agent that silently gets no session flags."""
        source = (LANE_DIR / "_agent_registry.sh").read_text()
        required = source.split("_REGISTRY_REQUIRED_ATTRS=(", 1)[1].split(")", 1)[0]
        for attr in ("AGENT_SESSION_FLAGS", "AGENT_SESSION_DENIED"):
            with self.subTest(attr=attr):
                self.assertIn(attr, required.split())


class CodexLaneTmp(unittest.TestCase):
    """harmonic-forge#756: every Codex lane excludes `/tmp` and `$TMPDIR` as
    sandbox writable roots (whose `.git` protection mount otherwise created an
    empty host `/tmp/.git`), and gets a private TMPDIR it can write instead.
    The live proof (AC2's `/tmp/.git` poll) is Lane 1's TC1; these assert the
    launch tuple it relies on."""

    KEYS = ["-c", "sandbox_workspace_write.exclude_slash_tmp=true",
            "-c", "sandbox_workspace_write.exclude_tmpdir_env_var=true"]
    ADD_DIRS = {
        "1": [".cache/codex-lane-tmp/lane1", ".claude/state/preclose"],
        "2": ["Harmonic_Projects/.worktrees", ".cache/codex-lane-tmp/lane2",
              ".cache/cymagraph"],
        "3": ["Harmonic_Projects/testplan", ".cache/codex-lane-tmp/lane3",
              ".cache/cymagraph"],
    }
    SENTINEL_TMPDIR = "/nonexistent/caller-tmpdir"

    def _run(self, tree, lane, args):
        return tree.run(lane, args, LANE_CAPTURE_EXTRA_ENV="TMPDIR,GIT_CEILING_DIRECTORIES",
                        TMPDIR=self.SENTINEL_TMPDIR)

    def test_codex_carries_both_keys_each_add_dir_and_a_private_tmpdir(self):
        with _FixtureTree() as tree:
            for lane in ("1", "2", "3"):
                for shape in ([], ["resume", "--last"]):
                    with self.subTest(lane=lane, shape=shape):
                        cell = self._run(tree, lane, ["--agent", "codex", "--", *shape])
                        self.assertTrue(cell["launched"], cell.get("stderr"))
                        args = _agent_args(cell)
                        # Both keys, once each, contiguous, before the caller's args.
                        start = args.index("-c")
                        self.assertEqual(args[start:start + 4], self.KEYS)
                        self.assertEqual(args.count("-c"), 2)
                        self.assertEqual(args[len(args) - len(shape):], shape)
                        self.assertLess(start + 4, len(args) - len(shape) + 1)
                        granted = [args[i + 1] for i, a in enumerate(args)
                                   if a == "--add-dir"]
                        expected = [f"{tree.home}/{d}" for d in self.ADD_DIRS[lane]]
                        self.assertEqual(granted, expected)
                        for path in expected:
                            self.assertTrue(Path(path).is_dir(), path)
                        tmpdir = cell["extra_env"]["TMPDIR"]
                        self.assertEqual(tmpdir, f"{tree.home}/.cache/codex-lane-tmp/lane{lane}")
                        self.assertIn(tmpdir, granted, "TMPDIR must be a writable root")
                        self.assertNotEqual(tmpdir, self.SENTINEL_TMPDIR)
                        # Codex mounts its empty `.git` at every writable root,
                        # TMPDIR included: discovery must stop above it.
                        self.assertEqual(
                            (cell["extra_env"]["GIT_CEILING_DIRECTORIES"] or "").split(":")[0], tmpdir)

    @needs_trusted_lane3_policy
    def test_claude_is_unchanged_and_keeps_the_callers_tmpdir(self):
        """TC7: no key, no add-dir, and TMPDIR is not overridden."""
        with _FixtureTree() as tree:
            for lane in ("1", "2", "3"):
                for agent in ("claude",):
                    with self.subTest(lane=lane, agent=agent):
                        cell = self._run(tree, lane, ["--agent", agent])
                        self.assertTrue(cell["launched"], cell.get("stderr"))
                        args = _agent_args(cell)
                        self.assertNotIn("--add-dir", args)
                        self.assertFalse(any("sandbox_workspace_write" in a for a in args))
                        self.assertEqual(cell["extra_env"]["TMPDIR"], self.SENTINEL_TMPDIR)
            self.assertFalse((tree.home / ".cache" / "codex-lane-tmp").exists()
                             and any((tree.home / ".cache" / "codex-lane-tmp").iterdir()),
                             "a non-Codex launch created a Codex lane dir")

    def test_passthrough_override_of_an_exclude_key_is_refused(self):
        """NC4: `-c` is last-wins and the launcher's keys come before
        passthrough, so an override must be refused, not left to precedence --
        in every spelling Codex accepts for a config override."""
        refused = (
            ["-c", "sandbox_workspace_write.exclude_slash_tmp=false"],
            ["-c", "sandbox_workspace_write.exclude_tmpdir_env_var=false"],
            ["--config", "sandbox_workspace_write.exclude_slash_tmp=false"],
            ["-csandbox_workspace_write.exclude_slash_tmp=false"],
            # cross-family verify: codex also accepts `-c=key=value`.
            ["-c=sandbox_workspace_write.exclude_slash_tmp=false"],
            ["--config=sandbox_workspace_write.exclude_tmpdir_env_var=false"],
            ["-c", "sandbox_workspace_write.exclude_some_future_key=false"],
            ["-c", "sandbox_workspace_write={exclude_slash_tmp=false}"],
            ["--config=sandbox_workspace_write={}"],
            ["-c", 'sandbox_workspace_write.writable_roots=["/tmp"]'],
            ["--config=sandbox_workspace_write.network_access=true"],
            ["exec", "-c", "sandbox_workspace_write.exclude_slash_tmp=false", "true"],
        )
        with _FixtureTree() as tree:
            for lane in ("1", "2", "3"):
                for args in refused:
                    with self.subTest(lane=lane, args=args):
                        cell = tree.run(lane, ["--agent", "codex", "--", *args])
                        self.assertFalse(cell["launched"])
                        self.assertIn("cannot be set, removed, or contradicted",
                                      cell["stderr"])

    def test_every_config_override_is_refused_and_prose_still_launches(self):
        """harmonic-forge#840 (sticky-wicket, operator ruling Q3) supersedes the
        NC4-era scoping to the sandbox_workspace_write table: a Codex lane now
        refuses every caller `-c`/`--config`/`-p`. Prose and a glob that merely
        look like config words are untouched."""
        refused = (["-c", "model_reasoning_effort=high"],
                   ["--config=model=gpt-5"],
                   ["-p", "sandbox_workspace_write is mentioned in prose"])
        allowed = (["sandbox_workspace_write is mentioned in prose"], ["*.md"])
        with _FixtureTree() as tree:
            for args in refused:
                with self.subTest(args=args):
                    cell = tree.run("2", ["--agent", "codex", "--", *args])
                    self.assertFalse(cell["launched"])
                    self.assertIn("cannot be set, removed, or contradicted", cell["stderr"])
            for args in allowed:
                with self.subTest(args=args):
                    cell = tree.run("2", ["--agent", "codex", "--", *args])
                    self.assertTrue(cell["launched"], cell.get("stderr"))
                    self.assertEqual(_agent_args(cell)[-len(args):], args)

    def test_the_deny_tokens_are_never_glob_expanded(self):
        """`registry_lane_denied_tokens` must emit each token literally even
        when the cwd holds a file a glob would match (harmonic-forge#756). Since
        #840 no token carries a `*`; a decoy named like a flag still never
        replaces one."""
        with _FixtureTree() as tree:
            (tree.main / "-cdecoy").write_text("")
            out = subprocess.run(
                ["bash", "-c",
                 f'source "{LANE_DIR}/_agent_registry.sh" && '
                 'registry_lane_denied_tokens codex 2'],
                cwd=tree.main, capture_output=True, text=True, check=True).stdout
            self.assertIn("-c", out.split())
            self.assertNotIn("-cdecoy", out)
            self.assertFalse(any("*" in token for token in out.split()))

    def test_lane3_compare_rejects_a_listed_token_going_missing(self):
        """NC3: the Lane 3 cell is justified by the closed list, and the
        comparator accepts ADDED listed tokens only -- dropping one the
        baseline already had (here `--sandbox`) is still a diff."""
        fixture = json.loads(BASELINE.read_text())
        additions = bc._load_lane3_additions(ADDITIONS)
        key = "lane3/codex/none"
        good = bc._apply_declared_deltas(fixture["cells"][key], "codex")
        good = json.loads(json.dumps(good))
        good["argv"] += self.KEYS
        self.assertEqual(bc.compare({"cells": {key: good}},
                                    {"cells": {key: fixture["cells"][key]}},
                                    additions), [])
        bad = json.loads(json.dumps(good))
        i = bad["argv"].index("--sandbox")
        del bad["argv"][i:i + 2]
        self.assertNotEqual(bc.compare({"cells": {key: bad}},
                                       {"cells": {key: fixture["cells"][key]}},
                                       additions), [])


# ---------------------------------------------------------------------------
# TC8 -- the AC8 regression baseline
# ---------------------------------------------------------------------------
class RegressionBaseline(unittest.TestCase):

    def test_claude_and_codex_tuples_match_the_committed_baseline(self):
        """TC8.  The fixture was captured from origin/main BEFORE any registry
        work; this is what makes AC8 falsifiable by Lane 3 rather than a claim
        in a completion report."""
        captured = bc.capture_all(LANE_DIR)
        fixture = json.loads(BASELINE.read_text())
        diffs = bc.compare(captured, fixture,
                           bc._load_lane3_additions(ADDITIONS))
        if lane3_policy_untrusted():
            # harmonic-forge#1156: only the lane3/claude rows need a launch
            # the trust check refuses here; every other row is still compared.
            diffs = [d for d in diffs if not d.startswith("lane3/claude/")]
        self.assertEqual(diffs, [], "\n".join(diffs))

    def test_the_baseline_covers_every_cell(self):
        fixture = json.loads(BASELINE.read_text())
        self.assertEqual(len(fixture["cells"]),
                         len(bc.LANES) * len(bc.AGENTS) * len(bc.ARG_SHAPES))


# ---------------------------------------------------------------------------
# TC10 -- AC9 version floors
# ---------------------------------------------------------------------------
class VersionFloors(unittest.TestCase):

    def test_installed_versions_are_accepted(self):
        with _FixtureTree() as tree:
            for agent in ("claude", "codex"):
                with self.subTest(agent=agent):
                    cell = tree.run("1", [], LANE_CLI=agent)
                    self.assertTrue(cell["launched"], cell.get("stderr"))

    def test_a_version_below_the_floor_is_rejected(self):
        below = {"claude": "2.0.999 (Claude Code)",
                 "codex": "codex-cli 0.156.9"}
        with _FixtureTree(versions=below) as tree:
            for agent in ("claude", "codex"):
                with self.subTest(agent=agent):
                    cell = tree.run("1", [], LANE_CLI=agent)
                    self.assertFalse(cell["launched"])
                    self.assertIn("below the supported minimum", cell["stderr"])

    def test_a_newer_version_is_accepted(self):
        """A floor is MINOR unless it names a patch, so a routine CLI upgrade
        does not become a false alarm -- two of the three CLIs moved between
        AC9's handoff and its implementation."""
        newer = {"claude": "9.9.9 (Claude Code)", "codex": "codex-cli 9.9.9"}
        with _FixtureTree(versions=newer) as tree:
            for agent in ("claude", "codex"):
                with self.subTest(agent=agent):
                    cell = tree.run("1", [], LANE_CLI=agent)
                    self.assertTrue(cell["launched"], cell.get("stderr"))

    def _claude_at(self, version: str) -> dict:
        with _FixtureTree(versions={"claude": version}) as tree:
            return tree.run("1", [], LANE_CLI="claude")

    def test_claude_below_the_patch_floor_is_refused(self):
        """harmonic-forge#1645 AC2: claude's floor names a patch, 2.1.328; an
        absent detected patch reads as 0."""
        for version in ("2.1.327 (Claude Code)", "2.1 (Claude Code)"):
            with self.subTest(version=version):
                cell = self._claude_at(version)
                self.assertFalse(cell["launched"])
                self.assertIn("below the supported minimum 2.1.328", cell["stderr"])

    def test_claude_at_or_above_the_patch_floor_launches(self):
        """harmonic-forge#1645 AC2: 3.1.0 catches a patch check that ignores a
        higher major."""
        for version in ("2.1.328 (Claude Code)", "2.2.0 (Claude Code)",
                        "3.1.0 (Claude Code)"):
            with self.subTest(version=version):
                cell = self._claude_at(version)
                self.assertTrue(cell["launched"], cell.get("stderr"))

    def test_codex_stays_minor_only(self):
        """The Codex floor names no patch (preclose pass 1: a launch at the
        floor alone cannot tell 0.157 from a patch-pinned 0.157.0)."""
        source = (LANE_DIR / "_agent_registry.sh").read_text()
        self.assertRegex(source, r'(?m)^\s*\[codex\]="0\.157"\s*$')
        with _FixtureTree(versions={"codex": "codex-cli 0.157.0"}) as tree:
            cell = tree.run("1", [], LANE_CLI="codex")
        self.assertTrue(cell["launched"], cell.get("stderr"))

    def test_a_malformed_floor_refuses_to_launch(self):
        """harmonic-forge#1645 threat model: `[ -lt ]` on `328x`, or on a
        component past Bash's integer range, returns 2, which an `if` reads
        as "not below"; the floor-shape check refuses both (preclose pass 1)."""
        integrity = RegistryIntegrity()
        for floor in ("2.1.328x", "2.1.9999999999999999999999", "2.1.1000000000"):
            with self.subTest(floor=floor):
                def malform(path: Path, floor: str = floor) -> None:
                    text = path.read_text()
                    path.write_text(text.replace('[claude]="2.1.328"', f'[claude]="{floor}"', 1))

                cell = integrity._run_with_broken_registry(malform)
                self.assertFalse(cell["launched"])
                self.assertIn("is not major.minor or major.minor.patch", cell["stderr"])

    def test_an_unparseable_version_refuses_to_launch(self):
        with _FixtureTree(versions={"codex": "no version here"}) as tree:
            cell = tree.run("1", [], LANE_CLI="codex")
            self.assertFalse(cell["launched"])
            self.assertIn("could not parse a version", cell["stderr"])

    def test_the_qualified_patch_versions_are_recorded(self):
        """AC9: 'with the supported range recorded'.  The floor catches a
        genuinely too-old CLI; the qualified patch version keeps the parity
        suite's claim (harmonic-forge#325) precise."""
        source = (LANE_DIR / "_agent_registry.sh").read_text()
        # harmonic-forge#1307 moved claude to the CLI its hook-merge probe ran on.
        for version in ('[claude]="2.1.322"', '[codex]="0.157.0"'):
            with self.subTest(version=version):
                self.assertIn(version, source)


# ---------------------------------------------------------------------------
# harmonic-forge#651 -- sync_rules.py --pull runs before the final exec
# ---------------------------------------------------------------------------
class PlatformRulesSync(unittest.TestCase):
    """Every lane launches through the shared `_cli_launch.sh`, which is where
    `sync_rules.py --pull` is invoked (immediately before the final exec, per
    the issue) -- so asserting it fires at all three lanes exercises the one
    shared call site rather than three separate ones. Best-effort by design:
    the fixture forge root has no `sync_rules.py` at all, which is
    exactly the "sync fails" case, and the launch must still proceed."""

    @needs_trusted_lane3_policy
    def test_sync_rules_pull_runs_and_failure_does_not_block_launch(self):
        with _FixtureTree() as tree:
            for lane in ("1", "2", "3"):
                with self.subTest(lane=lane):
                    cell = tree.run(lane, [])
                    self.assertTrue(cell["launched"], cell.get("stderr"))
                    self.assertIn("sync_rules.py --pull failed", cell["stderr"])
                    self.assertIn(f"continuing with the current {tree.forge} "
                                  "checkout", cell["stderr"])

    def test_sync_rules_pull_invoked_before_the_final_exec(self):
        """The call site lives in `_cli_launch.sh`, sourced by every launcher
        strictly before its own final `systemd-inhibit` invocation -- grepped
        directly, the same style `_read_launcher_source` already uses
        elsewhere in this file to check launcher script text rather than
        runtime behavior. harmonic-forge#751 replaced the launchers' `exec
        systemd-inhibit ...` with `lane_run_with_cleanup systemd-inhibit
        ...` (a child, not an exec, so the launcher survives to clean up) --
        this test now locates that final `systemd-inhibit` invocation instead
        of the retired `exec` keyword, keeping the same assertion intent."""
        source = (LANE_DIR / "_cli_launch.sh").read_text()
        self.assertIn("sync_rules.py", source)
        self.assertIn('--pull', source)
        for lane in ("1", "2", "3"):
            launcher = _code_only(LANE_DIR / f"lane{lane}")
            source_idx = launcher.find("_cli_launch.sh")
            # harmonic-forge#1531: the launch runs under `lane_inhibit`.
            inhibit_idx = launcher.rfind("lane_run_with_cleanup")
            self.assertGreater(inhibit_idx, source_idx,
                                f"lane{lane}: _cli_launch.sh must be sourced "
                                "before the final launch")

    def test_codex_startup_refuses_stale_gate_registration(self):
        """A Codex session must not start before the merge/close gates load."""
        source = (LANE_DIR / "_cli_launch.sh").read_text()
        self.assertIn('"$_lane_agent" = codex', source)
        self.assertIn("verify_codex_registration.py", source)
        self.assertIn('--path "$PWD/.codex/hooks.json"', source)
        self.assertIn("refusing to start an unguarded session", source)


class CodexHookPaths(unittest.TestCase):
    """harmonic-forge#1531 AC4 (TC4), driven through a Codex launch: the extra
    registrations checked come from instance.toml `codex_hook_paths`, never a
    path built into the launcher (sticky-wicket PATCH 2, P5)."""

    @staticmethod
    def _set_codex_paths(tree: _FixtureTree, line: str | None) -> None:
        import re as _re  # noqa: PLC0415
        toml = tree.instance_toml
        text = toml.read_text()
        assert len(_re.findall(r"(?m)^codex_hook_paths = .*$", text)) == 1
        toml.write_text(_re.sub(r"(?m)^codex_hook_paths = .*\n", "" if line is None else line + "\n", text))

    def test_absent_codex_hook_paths_launches_without_the_hrse2_registration(self):
        with _FixtureTree() as tree:
            self._set_codex_paths(tree, None)
            (tree.home / "Harmonic_Projects" / "HRSE2" / ".codex" / "hooks.json").unlink()
            cell = tree.run("1", ["--agent", "codex"])
            self.assertTrue(cell["launched"], cell.get("stderr"))
            self.assertEqual(cell["env"]["LANE_AGENT"], "codex")

    def test_a_valid_codex_hook_paths_is_forwarded_and_checked(self):
        """Post-verdict survivor 4: a configured registration reaches
        verify_codex_registration.py as its own `--path`, recorded through a
        `python3` shim first on PATH, and is really checked: the same value
        naming a missing file refuses the launch."""
        with _FixtureTree() as tree:
            extra = tree.root / "other-repo" / ".codex" / "hooks.json"
            extra.parent.mkdir(parents=True)
            shutil.copyfile(tree.home / "Harmonic_Projects" / "HRSE2" / ".codex" / "hooks.json", extra)
            calls = tree.root / "verify-calls.log"
            shim = tree.stub_bin / "python3"
            shim.write_text("#!/usr/bin/env bash\n"
                            'case "${1:-}" in *verify_codex_registration.py)\n'
                            f'  printf "%s\\0" "$@" >> "{calls}"; printf "\\n" >> "{calls}" ;;\nesac\n'
                            f'exec "{sys.executable}" "$@"\n')
            shim.chmod(0o755)
            self._set_codex_paths(tree, f'codex_hook_paths = ["{extra}"]')
            cell = tree.run("1", ["--agent", "codex"])
            self.assertTrue(cell["launched"], cell.get("stderr"))
            logged = calls.read_text().splitlines()
            self.assertEqual(len(logged), 1, logged)
            argv = [a for a in logged[0].split("\0") if a]
            paths = [argv[i + 1] for i, a in enumerate(argv) if a == "--path"]
            self.assertEqual(len(paths), 2, argv)  # this checkout's, then the configured one
            self.assertTrue(paths[0].endswith("/.codex/hooks.json"), paths)
            self.assertEqual(paths[1], str(extra))
            extra.unlink()
            cell = tree.run("1", ["--agent", "codex"])
            self.assertFalse(cell["launched"])
            self.assertIn("Codex hook registration is incomplete", cell["stderr"])

    def test_an_invalid_codex_hook_paths_refuses(self):
        with _FixtureTree() as tree:
            self._set_codex_paths(tree, 'codex_hook_paths = "rel"')
            cell = tree.run("1", ["--agent", "codex"])
            self.assertFalse(cell["launched"])
            self.assertIn("codex_hook_paths is invalid", cell["stderr"])


# ---------------------------------------------------------------------------
# harmonic-forge#751 -- lane launchers clean up on SIGHUP/exit
# ---------------------------------------------------------------------------
class LaneCleanupWrapper(unittest.TestCase):
    """Unit tests for `_lane_cleanup.sh`'s `lane_run_with_cleanup`, run
    directly with bash -- not through a full launcher, so these don't need a
    fixture tree. A fake `mise` on PATH records whether `mise run pc-down`
    was invoked; nothing here starts a real service."""

    CLEANUP_SH = LANE_DIR / "_lane_cleanup.sh"

    def _fake_mise_bin(self, tmp: Path, *, declares_pc_down: bool) -> Path:
        stub_bin = tmp / "stubbin"
        stub_bin.mkdir()
        calls_log = tmp / "mise_run_calls.log"
        tasks_file = tmp / "tasks_ls_output.txt"
        tasks_file.write_text("pc-down\n" if declares_pc_down else "check\nrestart\n")
        mise = stub_bin / "mise"
        mise.write_text(
            "#!/usr/bin/env bash\n"
            f"tasks_file={json.dumps(str(tasks_file))!s}\n"
            f"calls_log={json.dumps(str(calls_log))!s}\n"
            "if [ \"$1\" = tasks ] && [ \"$2\" = ls ]; then cat \"$tasks_file\"; exit 0; fi\n"
            "if [ \"$1\" = run ] && [ \"$2\" = pc-down ]; then "
            "echo called >> \"$calls_log\"; exit 0; fi\n"
            "exit 0\n"
        )
        mise.chmod(0o755)
        return stub_bin, calls_log

    def _run_wrapper(self, tmp: Path, stub_bin: Path, lane_name: str,
                      child_cmd: str) -> subprocess.CompletedProcess:
        script = tmp / "run.sh"
        script.write_text(
            "#!/usr/bin/env bash\n"
            "set -euo pipefail\n"
            f"_lane_name={lane_name}\n"
            f"source {json.dumps(str(self.CLEANUP_SH))!s}\n"
            f"lane_run_with_cleanup bash -c {json.dumps(child_cmd)!s}\n"
        )
        script.chmod(0o755)
        env = dict(os.environ)
        env["PATH"] = f"{stub_bin}{os.pathsep}{env['PATH']}"
        return subprocess.run(["bash", str(script)], cwd=tmp, env=env,
                               capture_output=True, text=True, timeout=30)

    def test_pc_down_runs_for_lane3_when_task_declared(self):
        with tempfile.TemporaryDirectory() as tmp_s:
            tmp = Path(tmp_s)
            stub_bin, calls_log = self._fake_mise_bin(tmp, declares_pc_down=True)
            proc = self._run_wrapper(tmp, stub_bin, "lane3", "exit 0")
            self.assertEqual(proc.returncode, 0, proc.stderr)
            self.assertTrue(calls_log.exists(),
                             "lane3 with a declared pc-down task must run it")

    def test_pc_down_skipped_when_task_not_declared(self):
        with tempfile.TemporaryDirectory() as tmp_s:
            tmp = Path(tmp_s)
            stub_bin, calls_log = self._fake_mise_bin(tmp, declares_pc_down=False)
            proc = self._run_wrapper(tmp, stub_bin, "lane3", "exit 0")
            self.assertEqual(proc.returncode, 0, proc.stderr)
            self.assertFalse(calls_log.exists(),
                              "no pc-down task declared -- nothing should run")

    def test_pc_down_never_runs_for_lane1_even_when_task_declared(self):
        """lane1 always runs in the shared main checkout, which on HRSE2
        legitimately runs the operator's persistent dev stack under the same
        `pc-down` task name -- see _lane_cleanup.sh's own comment. This is
        the AC2 guarantee made unconditional rather than "normally" true."""
        with tempfile.TemporaryDirectory() as tmp_s:
            tmp = Path(tmp_s)
            stub_bin, calls_log = self._fake_mise_bin(tmp, declares_pc_down=True)
            proc = self._run_wrapper(tmp, stub_bin, "lane1", "exit 0")
            self.assertEqual(proc.returncode, 0, proc.stderr)
            self.assertFalse(calls_log.exists(),
                              "lane1 must never run pc-down, task or not")

    def test_child_exit_status_is_propagated(self):
        with tempfile.TemporaryDirectory() as tmp_s:
            tmp = Path(tmp_s)
            stub_bin, _ = self._fake_mise_bin(tmp, declares_pc_down=False)
            proc = self._run_wrapper(tmp, stub_bin, "lane3", "exit 7")
            self.assertEqual(proc.returncode, 7)

    def test_cleanup_runs_exactly_once_on_group_hup(self):
        """The wrapper never backgrounds its child and never touches job
        control (see _lane_cleanup.sh's header) specifically so the child
        stays in the SAME process group as the wrapper -- the group a real
        terminal hangup signals as a whole. `Popen.send_signal` targets one
        pid only, which would not exercise that path, so this starts the
        wrapper in its own session (`start_new_session=True`) and signals
        the whole process GROUP with `os.killpg`, the way a real hangup
        does."""
        with tempfile.TemporaryDirectory() as tmp_s:
            tmp = Path(tmp_s)
            stub_bin, calls_log = self._fake_mise_bin(tmp, declares_pc_down=True)
            proc = subprocess.Popen(
                ["bash", "-c",
                 f"_lane_name=lane3; source {self.CLEANUP_SH}; "
                 "lane_run_with_cleanup bash -c 'sleep 30'"],
                cwd=tmp,
                env={**os.environ, "PATH": f"{stub_bin}{os.pathsep}{os.environ['PATH']}"},
                start_new_session=True,
            )
            time.sleep(1)
            os.killpg(os.getpgid(proc.pid), signal.SIGHUP)
            proc.wait(timeout=10)
            # The plain child (`sleep 30`, no HUP handler of its own) dies of
            # SIGHUP's own default disposition -- the same signal the
            # wrapper's trap survives long enough to clean up after.
            self.assertEqual(proc.returncode, 129)
            self.assertEqual(calls_log.read_text().count("called\n"), 1,
                              "cleanup must run exactly once, not once per "
                              "signal plus once on EXIT")

    def test_a_single_group_int_does_not_kill_the_session_early(self):
        """Regression test for the finding a preclose-inspection pass caught:
        an earlier design explicitly forwarded INT to the child and then
        immediately ran cleanup and exited, which would kill a live agent
        session on its first Ctrl-C (the CLI's normal single-press cancel
        gesture) instead of letting the CLI handle it. This wrapper does no
        such forwarding -- the child receives the terminal's SIGINT directly
        (same process group), and the wrapper's own trap is deferred until
        the foreground child actually returns. A child that ignores SIGINT
        entirely (`trap '' INT`, standing in for a CLI absorbing a cancel
        keypress) must keep running, and pc-down must not have fired yet,
        for as long as it keeps running after the group signal."""
        with tempfile.TemporaryDirectory() as tmp_s:
            tmp = Path(tmp_s)
            stub_bin, calls_log = self._fake_mise_bin(tmp, declares_pc_down=True)
            proc = subprocess.Popen(
                ["bash", "-c",
                 f"_lane_name=lane3; source {self.CLEANUP_SH}; "
                 "lane_run_with_cleanup bash -c "
                 "'trap \"\" INT; sleep 2; exit 42'"],
                cwd=tmp,
                env={**os.environ, "PATH": f"{stub_bin}{os.pathsep}{os.environ['PATH']}"},
                start_new_session=True,
            )
            time.sleep(0.5)
            os.killpg(os.getpgid(proc.pid), signal.SIGINT)
            time.sleep(0.5)
            self.assertIsNone(proc.poll(),
                               "a single Ctrl-C must not end the session "
                               "while the child is still ignoring it and "
                               "running")
            self.assertFalse(calls_log.exists(),
                              "cleanup must not run before the child "
                              "actually exits")
            proc.wait(timeout=10)
            self.assertEqual(proc.returncode, 42,
                              "the child's own natural exit status, not the "
                              "wrapper's fixed signal-trap code, since it "
                              "was never forwarded a terminating signal")
            self.assertEqual(calls_log.read_text().count("called\n"), 1)

    def test_stdin_is_preserved_without_job_control(self):
        """The rejected `"$@" &` design lost the child's stdin to /dev/null
        (bash's documented behaviour for an async command with job control
        off) -- verified live during review. This wrapper never backgrounds
        the child at all, so stdin needs no special handling; assert it
        actually reaches the child."""
        with tempfile.TemporaryDirectory() as tmp_s:
            tmp = Path(tmp_s)
            stub_bin, _ = self._fake_mise_bin(tmp, declares_pc_down=False)
            script = tmp / "run.sh"
            script.write_text(
                "#!/usr/bin/env bash\n"
                "set -euo pipefail\n"
                "_lane_name=lane3\n"
                f"source {json.dumps(str(self.CLEANUP_SH))!s}\n"
                "lane_run_with_cleanup cat\n"
            )
            script.chmod(0o755)
            env = dict(os.environ)
            env["PATH"] = f"{stub_bin}{os.pathsep}{env['PATH']}"
            result = subprocess.run(["bash", str(script)], cwd=tmp, env=env,
                                     input="hello from the terminal\n",
                                     capture_output=True, text=True, timeout=30)
            self.assertEqual(result.returncode, 0, result.stderr)
            self.assertEqual(result.stdout, "hello from the terminal\n")



class DeferredToolsLaunchPrompt(unittest.TestCase):
    """harmonic-forge#765: every Claude lane's launch prompt tells the session
    to load deferred MCP tools with ToolSearch before calling one unavailable
    (hrse#1392's root cause); Codex launches are unchanged."""

    # The whole sentence, head to tail: a substring of only its tail would
    # still pass if the leading clause were cut (preclose finding).
    SENTENCE = ('MCP tools such as mcp__claude-in-chrome__* may be deferred (names only '
                'until loaded): load them with ToolSearch("select:<names>") before '
                'concluding a tool is unavailable, and never report a browser or tool as '
                'unavailable from a names-only listing.')

    @needs_trusted_lane3_policy
    def test_every_claude_lane_carries_the_sentence(self):
        with _FixtureTree() as tree:
            for lane in ("1", "2", "3"):
                for agent in ("claude", "codex"):
                    with self.subTest(lane=lane, agent=agent):
                        cell = tree.run(lane, ["--agent", agent])
                        self.assertTrue(cell["launched"], cell.get("stderr"))
                        carried = any(self.SENTENCE in a for a in _agent_args(cell))
                        self.assertEqual(carried, agent == "claude")


class SilenceRuleLaunchPrompt(unittest.TestCase):
    """harmonic-forge#1306: every Claude lane's appended system prompt carries the
    silence rule (R-0395) after the hrse#1703 directive, so a fresh or cleared
    session reads it before its first belt event; Codex launches are unchanged."""

    HEAD = "Silence rule (R-0395)"
    PHRASES = ("R-0395", "final message exactly ·", "ScheduleWakeup", "queued-for-", "comment-watch", "operator asks")
    DIRECTIVE_TAIL = "unavailable from a names-only listing."

    @needs_trusted_lane3_policy
    def test_every_claude_lane_carries_the_rule_after_the_directive(self):
        with _FixtureTree() as tree:
            for lane in ("1", "2", "3"):
                for agent in ("claude", "codex"):
                    with self.subTest(lane=lane, agent=agent):
                        cell = tree.run(lane, ["--agent", agent])
                        self.assertTrue(cell["launched"], cell.get("stderr"))
                        args = _agent_args(cell)
                        flag = "--append-system-prompt"
                        value = args[args.index(flag) + 1] if flag in args else ""
                        carried = all(p in value for p in self.PHRASES)
                        self.assertEqual(carried, agent == "claude")
                        self.assertNotIn("not queued-for-", value)
                        if agent == "claude":
                            self.assertGreater(value.index(self.HEAD), value.index(self.DIRECTIVE_TAIL))
                        else:
                            self.assertFalse(any(self.HEAD in a for a in args))


class RouteFloorModWiring(unittest.TestCase):
    """harmonic-forge#1250 AC4: Claude launches load the mod, Codex launches do not,
    and a missing mod refuses with nothing launched."""

    def test_a_claude_launch_at_every_lane_loads_the_mod(self):
        with _FixtureTree() as tree:
            for lane in ("1", "2"):
                with self.subTest(lane=lane):
                    args = _agent_args(tree.run(lane, [], LANE_CLI="claude"))
                    at = args.index("--plugin-dir")
                    self.assertEqual(Path(args[at + 1]).resolve(), LANE_DIR.parent / "routing" / "mod")

    def test_a_codex_launch_carries_no_plugin_dir(self):
        with _FixtureTree() as tree:
            for lane in ("1", "2", "3"):
                with self.subTest(lane=lane):
                    self.assertNotIn("--plugin-dir", _agent_args(tree.run(lane, [], LANE_CLI="codex")))

    def test_the_real_mod_has_a_manifest(self):
        self.assertTrue((LANE_DIR.parent / "routing" / "mod" / ".claude-plugin" / "plugin.json").is_file())

    def test_a_missing_mod_refuses_and_launches_nothing(self):
        source = (LANE_DIR / "_cli_launch.sh").read_text()
        self.assertIn('[ -f "$_lane_dir/../routing/mod/.claude-plugin/plugin.json" ]', source)
        with _FixtureTree() as tree:
            lane_dir = _lane_dir_in_forge(tree.root)
            for path in LANE_DIR.iterdir():
                if path.is_file() and (path.name.startswith("_") or path.name in ("lane1", "lane2", "lane3")):
                    (lane_dir / path.name).write_text(path.read_text())
            shutil.copytree(LANE_DIR / "policies", lane_dir / "policies")
            tree.lane_dir = lane_dir
            cell = tree.run("2", [], LANE_CLI="claude")
            self.assertFalse(cell["launched"])
            self.assertIn("route mod missing", cell.get("stderr", ""))


class RouteFloorSignal(unittest.TestCase):
    """harmonic-forge#1250 AC7: a Claude launch exports the signal, a Codex launch drops an inherited one."""

    def _extra(self, tree, lane, agent, **env):
        cell = tree.run(lane, [], LANE_CLI=agent, LANE_CAPTURE_EXTRA_ENV="LANE_ROUTE_MOD", **env)
        return cell["extra_env"]["LANE_ROUTE_MOD"]

    def test_a_claude_launch_exports_it(self):
        with _FixtureTree() as tree:
            self.assertEqual(self._extra(tree, "2", "claude"), "1")

    def test_a_codex_launch_drops_an_inherited_value(self):
        with _FixtureTree() as tree:
            self.assertIsNone(self._extra(tree, "2", "codex", LANE_ROUTE_MOD="1"))


# ---------------------------------------------------------------------------
# harmonic-forge#1307 -- every Claude lane runs the Forge lane hook set
# ---------------------------------------------------------------------------
SET_FILE = LANE_DIR / "lane_hooks.json"


def _settings_value(cell: dict) -> dict:
    """The one `--settings` value a launch carried, parsed."""
    args = _agent_args(cell)
    return json.loads(args[args.index("--settings") + 1])


def _copied_forge_tools(tree: _FixtureTree) -> Path:
    """A real copy of tools/lane beside links to the siblings it reaches
    (onboard and settings for lane_hookset's imports, routing for the mod,
    hooks for Codex),
    so a test can change the copy's lane_hooks.json without touching the
    checkout. Returns the copied lane dir."""
    # harmonic-forge#1507: inside a `<root>/tools/` so _gh_config_dir.sh finds
    # tools/onboard two levels above the copy (the symlink resolves to the
    # real manifest, which registers the fixture origin).
    tools = tree.root / "fforge" / "tools"
    tools.mkdir(parents=True)
    shutil.copytree(LANE_DIR, tools / "lane",
                    ignore=shutil.ignore_patterns("__pycache__", ".pytest_cache"))
    for sibling in ("onboard", "routing", "hooks", "settings"):
        (tools / sibling).symlink_to(LANE_DIR.parent / sibling)
    return tools / "lane"


class LaneHookSet(unittest.TestCase):
    """AC2/AC5: one validated inline `--settings` at every Claude lane,
    holding the Forge lane hook set (and the Lane 3 policy where installed)."""

    SHAPES = (["-p", "two words here"], [], ["*.md"], ["--permission-mode", "plan"])

    def setUp(self):
        # Core plus the operator overlay (#1525), as the fixture HOME's link renders it (#1526).
        with unittest.mock.patch.object(lane_hookset, "render_checked",
                                        lambda data, _root: lane_hookset.render(data, "${HOME}/harmonic-forge")):
            self.set_hooks = lane_hookset.load_effective(SET_FILE, "operator", forge_root=LANE_DIR.parent.parent)["hooks"]

    def test_the_fill_in_command_texts_are_the_two_stored_shapes(self):
        """harmonic-forge#2218: the settings sync writes these, so they stay what a set may hold."""
        script = "tools/hooks/role_digest.py"
        filled = [text.replace("{script}", script) for text in (hookset_root.PLAIN_COMMAND, hookset_root.GUARDED_COMMAND)]
        self.assertEqual([[bool(t.fullmatch(c)) for t in hookset_root.TEMPLATES] for c in filled],
                         [[True, False], [False, True]])

    @needs_trusted_lane3_policy
    def test_every_claude_lane_passes_the_set_exactly_once(self):
        with _FixtureTree() as tree:
            for lane in ("1", "2", "3"):
                for shape in self.SHAPES:
                    with self.subTest(lane=lane, shape=shape):
                        cell = tree.run(lane, shape, LANE_CLI="claude")
                        self.assertTrue(cell["launched"], cell.get("stderr"))
                        self.assertEqual(_agent_args(cell).count("--settings"), 1)
                        self.assertEqual(_settings_value(cell)["hooks"], self.set_hooks)

    def test_the_settings_precede_the_passthrough(self):
        """A `resume` or `-p` passthrough still receives the set."""
        with _FixtureTree() as tree:
            for shape in (["-p", "x"], ["--resume", "abc"]):
                with self.subTest(shape=shape):
                    args = _agent_args(tree.run("2", shape, LANE_CLI="claude"))
                    self.assertEqual(args[-len(shape):], shape)
                    self.assertLess(args.index("--settings"), len(args) - len(shape))

    def test_the_settings_sit_at_the_policy_position(self):
        """Right after the system prompt (step 4), before the mod and the name."""
        with _FixtureTree() as tree:
            args = _agent_args(tree.run("1", [], LANE_CLI="claude"))
            at = args.index("--settings")
            self.assertEqual(args[at - 2], "--append-system-prompt")
            self.assertEqual(args[at + 2], "--plugin-dir")

    def test_codex_carries_no_settings(self):
        with _FixtureTree() as tree:
            for lane in ("1", "2", "3"):
                with self.subTest(lane=lane):
                    cell = tree.run(lane, [], LANE_CLI="codex")
                    self.assertTrue(cell["launched"], cell.get("stderr"))
                    self.assertNotIn("--settings", _agent_args(cell))

    def test_the_settings_declare_hooks_enabled(self):
        with _FixtureTree() as tree:
            value = _settings_value(tree.run("2", [], LANE_CLI="claude"))
            self.assertIs(value["disableAllHooks"], False)
            self.assertNotIn("lane_only", value)
            self.assertNotIn("schema", value)

    def _refused(self, tree, lane_dir, lane="2"):
        tree.lane_dir = lane_dir
        cell = tree.run(lane, [], LANE_CLI="claude")
        self.assertFalse(cell["launched"], "a launch with no valid set must exec nothing")
        self.assertNotEqual(cell["returncode"], 0)
        self.assertIn("refusing to start a session with no guards", cell["stderr"])
        return cell

    def test_a_missing_set_refuses_and_execs_nothing(self):
        with _FixtureTree() as tree:
            lane_dir = _copied_forge_tools(tree)
            (lane_dir / "lane_hooks.json").unlink()
            self.assertIn("lane hook set is missing", self._refused(tree, lane_dir)["stderr"])

    def test_an_empty_set_refuses(self):
        for content in ("", "{}", json.dumps({"schema": 1, "disableAllHooks": False,
                                              "lane_only": [], "hooks": {}})):
            with self.subTest(content=content), _FixtureTree() as tree:
                lane_dir = _copied_forge_tools(tree)
                (lane_dir / "lane_hooks.json").write_text(content)
                self._refused(tree, lane_dir)

    def test_an_invalid_set_refuses(self):
        def event_a_string(d):
            d["hooks"]["Stop"] = "oops"

        def disable_dropped(d):
            del d["disableAllHooks"]

        def unknown_key(d):
            d["permissions"] = {"allow": ["Bash(*)"]}
        for mutate in (event_a_string, disable_dropped, unknown_key):
            with self.subTest(mutate=mutate.__name__), _FixtureTree() as tree:
                lane_dir = _copied_forge_tools(tree)
                data = json.loads(SET_FILE.read_text())
                mutate(data)
                (lane_dir / "lane_hooks.json").write_text(json.dumps(data))
                self._refused(tree, lane_dir)

    def test_the_set_is_built_after_the_rules_pull(self):
        """A set the rules pull changes is the one passed: the build runs
        after `sync_rules.py --pull`, not before it. The pull changes a core
        handler's timeout rather than retiring a script: a core script
        retired since the frozen f61ac37 record counts as an operator handler
        the overlay lacks, which refuses until the record is refreshed
        (harmonic-forge#1525)."""
        with _FixtureTree() as tree:
            lane_dir = _copied_forge_tools(tree)
            stub = tree.home / "harmonic-forge" / "sync_rules.py"
            stub.write_text(
                "import json, sys\n"
                f"path = {str(lane_dir / 'lane_hooks.json')!r}\n"
                "data = json.load(open(path))\n"
                "block = next(b for b in data['hooks']['PreToolUse'] if b.get('matcher') == 'SendMessage')\n"
                "block['hooks'][0]['timeout'] = 77\n"
                "json.dump(data, open(path, 'w'))\n")
            tree.lane_dir = lane_dir
            cell = tree.run("1", [], LANE_CLI="claude")
            self.assertTrue(cell["launched"], cell.get("stderr"))
            timeouts = [h.get("timeout") for b in _settings_value(cell)["hooks"]["PreToolUse"]
                        if b.get("matcher") == "SendMessage" for h in b["hooks"]]
            self.assertEqual(timeouts[:1], [77])

    def test_a_core_script_retired_since_the_frozen_record_refuses_naming_it(self):
        """The operator handler set is derived as the frozen f61ac37 record
        minus what the core set wires, so a retired core script reads as a
        handler the overlay lacks: the launch refuses, naming the script and
        the record to refresh, rather than build silently (harmonic-forge#1525)."""
        with _FixtureTree() as tree:
            lane_dir = _copied_forge_tools(tree)
            data = json.loads(SET_FILE.read_text())
            data["hooks"]["PreToolUse"] = [b for b in data["hooks"]["PreToolUse"]
                                           if b.get("matcher") != "SendMessage"]
            (lane_dir / "lane_hooks.json").write_text(json.dumps(data))
            tree.lane_dir = lane_dir
            cell = tree.run("1", [], LANE_CLI="claude")
            self.assertFalse(cell["launched"])
            self.assertIn("deny_cross_session_contact.py", cell["stderr"])
            self.assertIn("lane_hooks_f61ac37_tuples.json", cell["stderr"])

    def _refuses_flag(self, flag):
        with _FixtureTree() as tree:
            for lane in ("1", "2", "3"):
                for form in ([flag], [f"{flag}=x"], ["--", flag]):
                    with self.subTest(lane=lane, form=form):
                        cell = tree.run(lane, form, LANE_CLI="claude")
                        self.assertFalse(cell["launched"])
                        self.assertIn(f"'{flag}' is supplied or excluded", cell["stderr"])

    def test_bare_and_safe_mode_passthrough_are_refused(self):
        for flag in ("--bare", "--safe-mode"):
            with self.subTest(flag=flag):
                self._refuses_flag(flag)

    def test_setting_sources_passthrough_is_refused(self):
        self._refuses_flag("--setting-sources")

    def test_restricted_passthrough_is_refused(self):
        self._refuses_flag("--restricted")

    def _refuses_env(self, name):
        with _FixtureTree() as tree:
            cell = tree.run("2", [], LANE_CLI="claude", **{name: "1"})
            self.assertFalse(cell["launched"])
            self.assertIn(f"{name} is set -- it disables hooks", cell["stderr"])
            settings = tree.home / ".claude" / "settings.json"
            settings.parent.mkdir(parents=True, exist_ok=True)
            settings.write_text(json.dumps({"env": {name: "1"}}))
            cell = tree.run("2", [], LANE_CLI="claude")
            self.assertFalse(cell["launched"])
            self.assertIn(f"{name} in {settings}", cell["stderr"])
            self.assertIn("is not allowed at a lane", cell["stderr"])
            settings.unlink()
            # Codex has no set, so it does not refuse on these.
            self.assertTrue(tree.run("2", [], LANE_CLI="codex", **{name: "1"})["launched"])

    def test_claude_code_simple_refuses_from_env_and_from_a_settings_env_block(self):
        self._refuses_env("CLAUDE_CODE_SIMPLE")

    def test_claude_code_safe_mode_refuses_from_env_and_from_a_settings_env_block(self):
        self._refuses_env("CLAUDE_CODE_SAFE_MODE")

    def test_claude_code_restricted_refuses_from_env_and_from_a_settings_env_block(self):
        """Pass 1 survivor 2: what `--restricted` sets, so project deny hooks drop."""
        self._refuses_env("CLAUDE_CODE_RESTRICTED")

    def test_claude_code_use_cowork_plugins_refuses_from_env_and_from_a_settings_env_block(self):
        """User settings come from cowork_settings.json, so user-level hooks drop."""
        self._refuses_env("CLAUDE_CODE_USE_COWORK_PLUGINS")

    def _settings_env_cell(self, where, env, **run_env):
        """Launch Lane 2 with one settings file carrying `env`, then remove it."""
        with _FixtureTree() as tree:
            path = {
                "user": tree.home / ".claude" / "settings.json",
                "project": tree.lane2 / ".claude" / "settings.json",
                "project-local": tree.lane2 / ".claude" / "settings.local.json",
            }[where]
            path.parent.mkdir(parents=True, exist_ok=True)
            backup = path.read_text() if path.is_file() else None
            path.write_text(json.dumps({"env": env}))
            try:
                return path, tree.run("2", [], LANE_CLI="claude", **run_env)
            finally:
                if backup is None:
                    path.unlink()
                else:
                    path.write_text(backup)

    def test_path_in_a_project_settings_env_block_refuses(self):
        """Pass 2 survivor 2 (K-18): a `PATH` there would swap the interpreter
        every set hook runs under. No name list holds it; deny-by-default does."""
        for where in ("project", "project-local"):
            with self.subTest(where=where):
                path, cell = self._settings_env_cell(where, {"PATH": "/tmp/fake-bin"})
                self.assertFalse(cell["launched"])
                self.assertIn(f"PATH in {path}", cell["stderr"])
                self.assertIn("is not allowed at a lane", cell["stderr"])

    def test_an_allowlisted_key_in_a_project_settings_env_block_refuses(self):
        """The allowlist is for the user and managed tiers only."""
        path, cell = self._settings_env_cell(
            "project", {"CLAUDE_CODE_ENABLE_TODO_TOOLS": "1"})
        self.assertFalse(cell["launched"])
        self.assertIn(f"CLAUDE_CODE_ENABLE_TODO_TOOLS in {path}", cell["stderr"])

    def test_an_allowlisted_user_settings_env_key_launches(self):
        for key in ("CLAUDE_CODE_DISABLE_FEEDBACK_SURVEY", "CLAUDE_CODE_ENABLE_TODO_TOOLS",
                    "CLAUDE_CODE_PLUGIN_DIRS"):
            with self.subTest(key=key):
                _, cell = self._settings_env_cell("user", {key: "1"})
                self.assertTrue(cell["launched"], cell.get("stderr"))

    def test_an_unknown_user_settings_env_key_refuses(self):
        for key in ("PATH", "LD_PRELOAD", "PYTHONPATH", "SOME_FUTURE_KEY"):
            with self.subTest(key=key):
                path, cell = self._settings_env_cell("user", {key: "x"})
                self.assertFalse(cell["launched"])
                self.assertIn(f"{key} in {path}", cell["stderr"])

    def test_a_non_object_settings_env_refuses(self):
        path, cell = self._settings_env_cell("project", ["PATH=/tmp"])
        self.assertFalse(cell["launched"])
        self.assertIn(f"a non-object `env` in {path}", cell["stderr"])

    def test_the_user_settings_are_read_where_claude_config_dir_points(self):
        """The check reads the file the CLI reads: `${CLAUDE_CONFIG_DIR:-$HOME/.claude}`.
        With the directory pinned, that is $HOME/.claude, trailing slash or not."""
        with _FixtureTree() as tree:
            path = tree.home / ".claude" / "settings.json"
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_text(json.dumps({"env": {"PATH": "/tmp/fake-bin"}}))
            cell = tree.run("2", [], LANE_CLI="claude",
                            CLAUDE_CONFIG_DIR=f"{tree.home}/.claude/")
            self.assertFalse(cell["launched"])
            self.assertIn(f"PATH in {tree.home}/.claude//settings.json", cell["stderr"])

    def test_claude_config_dir_elsewhere_refuses(self):
        """Pass 2 survivor 1 (K-19): a relocated user tier drops every
        user-level hook, so only $HOME/.claude is accepted."""
        with _FixtureTree() as tree:
            other = tree.root / "elsewhere"
            other.mkdir()
            cell = tree.run("2", [], LANE_CLI="claude", CLAUDE_CONFIG_DIR=str(other))
            self.assertFalse(cell["launched"])
            self.assertTrue(
                cell["stderr"].startswith(f"lane2: CLAUDE_CONFIG_DIR is set to '{other}'"),
                cell["stderr"])
            for ok in (f"{tree.home}/.claude", f"{tree.home}/.claude/"):
                with self.subTest(ok=ok):
                    self.assertTrue(tree.run("2", [], LANE_CLI="claude",
                                             CLAUDE_CONFIG_DIR=ok)["launched"])
            # Codex reads no Claude settings, so it is not refused.
            self.assertTrue(tree.run("2", [], LANE_CLI="codex",
                                     CLAUDE_CONFIG_DIR=str(other))["launched"])

    def test_xdg_config_home_elsewhere_refuses(self):
        """Test Case 10 (harmonic-forge#1525): a relocated XDG_CONFIG_HOME
        relocates instance.toml, whose overlay declaration chooses the hook
        set, so only $HOME/.config is accepted at a Claude lane."""
        with _FixtureTree() as tree:
            other = tree.root / "elsewhere"
            (other / "harmonic-forge").mkdir(parents=True)
            (other / "harmonic-forge" / "instance.toml").write_text('lane_hook_overlay = "none"\n')
            cell = tree.run("1", [], LANE_CLI="claude", XDG_CONFIG_HOME=str(other))
            self.assertFalse(cell["launched"])
            self.assertTrue(
                cell["stderr"].startswith(f"lane1: XDG_CONFIG_HOME is set to '{other}'"),
                cell["stderr"])
            self.assertIn("harmonic-forge#1525", cell["stderr"])
            for ok in (f"{tree.home}/.config", f"{tree.home}/.config/",
                       f"{tree.home}/.config//", "rel/config"):
                with self.subTest(ok=ok):
                    cell = tree.run("1", [], LANE_CLI="claude", XDG_CONFIG_HOME=ok)
                    self.assertTrue(cell["launched"], cell.get("stderr"))
            # Codex builds no hook set, so it is not refused.
            self.assertTrue(tree.run("1", [], LANE_CLI="codex",
                                     XDG_CONFIG_HOME=str(other))["launched"])

    def test_the_declared_overlay_chooses_the_launched_set(self):
        """Test Case 6 (harmonic-forge#1525): "operator" launches the
        effective set, "none" launches the core set and says so, and no
        declaration launches nothing."""
        six = ("belt_wakeup.py", "enforce_belt_arming.py", "deny_retired_belt_sweep.py",
               "grant_loop_override.py", "gate_feedback_memory_write.py",
               "memory_fold_notice.py")
        with _FixtureTree() as tree:
            cell = tree.run("1", [], LANE_CLI="claude")
            self.assertTrue(cell["launched"], cell.get("stderr"))
            hooks = _settings_value(cell)["hooks"]
            self.assertEqual(hooks, self.set_hooks)
            self.assertTrue(any("enforce_belt_arming.py" in h["command"]
                                for _e, _m, h in lane_hookset.handlers({"PreToolUse": hooks["PreToolUse"]})))

            tree.instance_toml.write_text('lane_hook_overlay = "none"\n')
            cell = tree.run("1", [], LANE_CLI="claude")
            self.assertTrue(cell["launched"], cell.get("stderr"))
            text = json.dumps(_settings_value(cell))
            self.assertEqual([s for s in six if s in text], [])
            self.assertIn("NOT wired", cell["stderr"])

            tree.instance_toml.unlink()
            cell = tree.run("1", [], LANE_CLI="claude")
            self.assertFalse(cell["launched"])
            self.assertIn("harmonic-forge#1525", cell["stderr"])

    def test_lane3_passes_one_settings_holding_policy_and_set(self):
        """Kill check 5: the Lane 3 policy and the set reach the session as one
        merged `--settings`, and both take effect."""
        helper = ClaudeLane3Settings()
        text, policy_permissions = helper._policy_with_extra_ask()
        with _FixtureTree() as tree:
            policy = helper._install(tree, text)
            cell = helper._run(tree, helper._copy_lane_dir(tree, policy, os.getuid()))
            self.assertTrue(cell["launched"], cell.get("stderr"))
            self.assertEqual(_agent_args(cell).count("--settings"), 1)
            value = _settings_value(cell)
            self.assertEqual(value["hooks"], self.set_hooks)
            self.assertEqual(value["permissions"], policy_permissions)
            self.assertIn(helper.EXTRA_ASK, value["permissions"]["ask"])
            self.assertNotIn(str(policy), _agent_args(cell))

    def test_lane3_with_the_policy_absent_carries_the_set(self):
        """Change 5: the settings index and path live outside the policy `if`."""
        helper = ClaudeLane3Settings()
        with _FixtureTree() as tree:
            lane_dir = helper._copy_lane_dir(tree, tree.root / "nowhere" / "p.json", os.getuid())
            cell = helper._run(tree, lane_dir)
            self.assertTrue(cell["launched"], cell.get("stderr"))
            value = _settings_value(cell)
            self.assertEqual(value["hooks"], self.set_hooks)
            self.assertEqual(value["permissions"], {"ask": ["REPL"]})

    def test_a_policy_carrying_hooks_refuses(self):
        """Neither source may override the other."""
        helper = ClaudeLane3Settings()
        with _FixtureTree() as tree:
            policy = helper._install(tree, json.dumps({"hooks": {}, "permissions": {"allow": []}}))
            cell = helper._run(tree, helper._copy_lane_dir(tree, policy, os.getuid()))
            self.assertFalse(cell["launched"])
            self.assertIn("refusing to start a session with no guards", cell["stderr"])

    def test_the_registry_declares_the_set_and_the_refusals(self):
        source = (LANE_DIR / "_agent_registry.sh").read_text()
        self.assertIn('declare -A AGENT_HOOK_SET=(\n  [claude]="lane_hooks.json"\n  [codex]=""', source)
        self.assertIn('[claude]="CLAUDE_CODE_SIMPLE CLAUDE_CODE_SAFE_MODE CLAUDE_CODE_RESTRICTED '
                      'CLAUDE_CODE_USE_COWORK_PLUGINS"', source)
        # Operator ruling 2026-11-11: exactly the keys in the user settings that day,
        # plus CLAUDE_CODE_PLUGIN_DIRS, reviewed in harmonic-forge#2132.
        self.assertIn('declare -A AGENT_SETTINGS_ENV_ALLOWED=(\n  [claude]="CLAUDE_CODE_DISABLE_FEEDBACK_SURVEY '
                      'CLAUDE_CODE_ENABLE_TODO_TOOLS CLAUDE_CODE_PLUGIN_DIRS"\n  [codex]=""', source)



class InheritedGhRepoTests(unittest.TestCase):
    """harmonic-forge#1540: the slot script unsets an inherited GH_REPO."""

    def _source(self, origin: str, acct_home: str | None = None) -> str:
        import subprocess, tempfile
        script = Path(__file__).resolve().parent / "_gh_config_dir.sh"
        with tempfile.TemporaryDirectory() as tmp:
            subprocess.run(["git", "init", "-q", tmp], check=True)
            subprocess.run(["git", "-C", tmp, "remote", "add", "origin", origin], check=True)
            env = {"PATH": os.environ["PATH"], "HOME": tmp, "GH_REPO": "vitalharmony/hrse",
                   "GH_ACCT_HOME": acct_home if acct_home is not None else tmp}
            out = subprocess.run(
                ["bash", "-c", f'target="{tmp}"; source "{script}" 2>/dev/null; echo "GH_REPO=[${{GH_REPO-unset}}]"'],
                env=env, capture_output=True, text=True)
            return out.stdout

    def test_an_inherited_gh_repo_is_unset_before_the_first_refusal(self):
        """A relative GH_ACCT_HOME refuses first of all; GH_REPO is already gone."""
        self.assertIn("GH_REPO=[unset]", self._source("https://github.com/vitalharmony/hrse.git",
                                                      acct_home="relative/slots"))

    def test_an_inherited_gh_repo_is_unset_for_a_non_github_origin(self):
        self.assertIn("GH_REPO=[unset]", self._source("https://example.invalid/o/r.git"))

    def test_an_inherited_gh_repo_is_unset_for_a_harmonicarchitect_origin(self):
        self.assertIn("GH_REPO=[unset]", self._source("git@github.com:harmonicarchitect/x.git"))


if __name__ == "__main__":
    unittest.main()
