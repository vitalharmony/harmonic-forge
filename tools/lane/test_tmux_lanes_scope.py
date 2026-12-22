"""hrse#2258: `lanes-claude` (formerly HRSE2 `research/tmux_lanes_claude.sh`) scopes its daemon-hosted name fallback to the workspace.
At teardown the scope is derived from where the live tmux panes are; at launch it is the
directories being launched. Driven as the real script with stub `tmux`/`lane*`/`claude`
binaries on PATH and HOME in a temp dir: nothing here starts tmux, touches a real session, or
reads the real `claude`. Only `--dry-run` and `--stop-advisor` are driven; `--stop-lanes`
also signals unowned belt watchers machine-wide, so it is covered through `lane_targets`."""
import json
import os
import re
import shutil
import subprocess
import tempfile
import time
import unittest
from pathlib import Path

SCRIPT = Path(__file__).resolve().parent / "lanes-claude"


def _exe(path: Path, body: str) -> None:
    path.write_text("#!/bin/sh\n" + body, encoding="utf-8")
    path.chmod(0o755)


def _env(tmp_path: Path) -> dict:
    bindir = tmp_path / "bin"
    if not bindir.exists():
        bindir.mkdir()
        for name in ("lane1", "lane2", "lane3"):
            _exe(bindir / name, "exit 0\n")
        # The stubs are steered by env vars so one set serves every test.
        _exe(bindir / "tmux", 'case "$1" in\n'
             '  has-session) [ -n "$STUB_HAS_SESSION" ] && exit 0 || exit 1;;\n'
             '  list-panes) target=""; prev=""\n'
             '    for a in "$@"; do [ "$prev" = "-t" ] && target="$a"; prev="$a"; done\n'
             '    case "$*" in\n'
             '      *pane_current_path*) [ "$target" = "=$STUB_PANE_TARGET" ] && printf "%s\\n" $STUB_PANE_PATHS;;\n'
             '      *) [ "$target" = "=$STUB_PANE_TARGET" ] && printf "%s\\n" $STUB_PANE_PIDS;;\n'
             '    esac; exit 0;;\n'
             'esac\nexit 0\n')
        _exe(bindir / "claude", 'case "$1" in\n'
             '  agents) printf "%s" "${STUB_AGENTS:-[]}";;\n'
             '  stop) echo "stop $2" >> "$STUB_LOG";;\n'
             'esac\nexit 0\n')
    home = tmp_path / "home"
    home.mkdir(exist_ok=True)
    env = {k: v for k, v in os.environ.items()
           if k not in ("DISPLAY", "WAYLAND_DISPLAY", "TMUX", "STUB_HAS_SESSION", "STUB_PANE_PIDS",
                        "STUB_PANE_PATHS", "STUB_PANE_TARGET", "STUB_AGENTS", "STUB_LOG")}
    return {**env, "PATH": f"{bindir}:{os.environ['PATH']}", "HOME": str(home),
            "STUB_LOG": str(tmp_path / "claude.log")}


def _repo(tmp_path: Path, name: str) -> Path:
    path = tmp_path / name
    path.mkdir()
    subprocess.run(["git", "init", "-q", str(path)], check=True)
    return path.resolve()


def _run(tmp_path: Path, *args: str, cwd=None, **env_extra) -> subprocess.CompletedProcess:
    return subprocess.run(["bash", str(SCRIPT), *args], capture_output=True, text=True,
                          env={**_env(tmp_path), **env_extra}, cwd=cwd or tmp_path, timeout=60)


def _stopped(tmp_path: Path) -> list:
    log = tmp_path / "claude.log"
    return log.read_text().split("\n")[:-1] if log.exists() else []


def _expected(base: Path) -> set:
    return {str(base), f"{base}-lane2", f"{base}-lane3"}


def _advisor(session_id: str, cwd: Path) -> dict:
    return {"sessionId": session_id, "id": session_id, "kind": "background", "name": "Advisor",
            "cwd": str(cwd)}


_SHELL_TARGET = re.compile(r'tmux (?P<cmd>[a-z-]+)[^\n]*? -t (?P<target>"[^"]*"|\S+)')
_PY_TARGET = re.compile(r'"tmux", "(?P<cmd>[a-z-]+)"[^\n]*"-t", (?P<target>[^,\n]+)')
#: Commands that stop, probe or rewire a session BY NAME: on the teardown/launch-guard path a
#: bare `-t NAME` prefix-matches (`lanes` also matches `lanes-b`), so each must be `=`-anchored.
_ANCHORED = {"kill-session", "has-session", "set-hook", "list-panes", "list-clients"}
#: Non-destructive attach/config/creation targets on a session this script just created or
#: verified by an exact has-session; deliberately not anchored (hrse#2258 sticky-wicket: pulling
#: the attach flow into this diff is scope creep). A NEW tmux command must be added here or
#: to _ANCHORED on purpose.
_ATTACH_ALLOWLIST = {"select-window", "switch-client", "attach-session", "attach", "select-layout", "set-option",
                     "select-pane", "new-session", "split-window",
                     "respawn-pane"}  # harmonic-forge#2086: its target is a pane id, matched exactly


def _tmux_env(tmp_path):
    env = {**os.environ, "TMUX_TMPDIR": str(tmp_path)}
    env.pop("TMUX", None)
    return env


def _stub_path(tmp_path, **stubs):
    """A PATH dir of shell stubs: name -> script body; every call is appended to <name>.log."""
    bin_dir = tmp_path / "stubbin"
    bin_dir.mkdir()
    for name, body in stubs.items():
        stub = bin_dir / name
        stub.write_text(f'#!/bin/sh\nprintf "%s\\n" "$*" >> {tmp_path}/{name}.log\n{body}\n')
        stub.chmod(0o755)
    return bin_dir


def _function(name: str) -> str:
    """The launcher's own shell function `name`, whole."""
    match = re.search(rf"^{name}\(\) \{{\n.*?\n\}}$", SCRIPT.read_text(), re.S | re.M)
    assert match, f"{name}() not found in the launcher"
    return match.group(0)


def _pane_commands() -> list:
    """Every pane command the launcher writes, as bash expands it: [(command, pane kind)]."""
    raw = re.findall(r'^\s*"((?:\$\(title_env "[^"]*"\))?(?:lane[123] --agent claude|claude --model)'
                     r'.*exec bash)"\)"$', SCRIPT.read_text(), re.M)
    out = []
    for text in raw:
        script = (f"{_function_line('title_env')}\nlane1_title='vh:lane1 - X Y'; l1b_title='vh:lane1 - X Y'\n"
                  f'advisor_label=vh:advisor\nprintf %s "{text}"')
        done = subprocess.run(["bash", "-c", script], capture_output=True, text=True, check=True)
        out.append((done.stdout, "advisor" if text.startswith("claude --model") else "lane"))
    return out


def _function_line(name: str) -> str:
    return next(line for line in SCRIPT.read_text().splitlines() if line.startswith(f"{name}() {{"))


def _reattach_branch() -> str:
    text = SCRIPT.read_text()
    branch = text[text.index('if tmux has-session -t "=$session"'):]
    return branch[:branch.index("  attach_or_switch\n  exit 0")] + "fi\n"


class TmuxLanesScopeTests(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self._tmp.cleanup)
        self.tmp_path = Path(self._tmp.name).resolve()


    def _socket_dir(self):
        """A short TMUX_TMPDIR (harmonic-forge#1211): tmux's socket path must fit sun_path
        (~107 bytes), and l1-post's private TMPDIR under ~/.cache/hrse-scratch does not."""
        path = tempfile.mkdtemp(prefix="tmx", dir="/tmp")
        self.addCleanup(shutil.rmtree, path, ignore_errors=True)
        return path
    def test_dry_run_prints_the_launch_dirs_and_writes_nothing(self):
        repo = _repo(self.tmp_path, "proj")
        done = _run(self.tmp_path, "--session", "t1", "--project", str(repo), "--dry-run")
        assert done.returncode == 0, done.stderr
        for directory in _expected(repo):
            assert f"  {directory}\n" in done.stdout
        assert not (self.tmp_path / "home" / ".cache" / "lanes-claude").exists()

    def test_the_advisor_launches_at_opus_medium_effort(self):
        """harmonic-forge#1010: both Advisor launch strings and the banner say medium,
        so the first-launch and re-create copies cannot drift apart."""
        text = SCRIPT.read_text()
        launch = "claude --model opus --effort medium --permission-mode plan --name '$advisor_label'"
        assert text.count(launch) == 2
        assert "--effort high" not in text
        done = _run(self.tmp_path, "--session", "t9", "--project", str(_repo(self.tmp_path, "proj")),
                    "--dry-run")
        assert done.returncode == 0, done.stderr
        assert "(Opus, medium effort, plan mode)" in done.stdout


    def test_a_lane_worktree_source_derives_its_main_checkout_base(self):
        main, lane2 = _repo(self.tmp_path, "proj"), _repo(self.tmp_path, "proj-lane2")
        done = _run(self.tmp_path, "--session", "t3", "--lane1-dir", str(main), "--lane2-dir", str(lane2),
                    "--lane3-dir", str(main), "--advisor-dir", str(main), "--dry-run")
        assert done.returncode == 0, done.stderr
        listed = {line.strip() for line in done.stdout.split("workspace dirs")[1].splitlines()[1:] if line.strip()}
        assert listed == _expected(main)


    def test_stop_advisor_stops_only_the_closing_workspaces_daemon_hosted_advisor(self):
        """The scope comes from the panes: a pane in repo A means advisor A is stopped and
        advisor B (another workspace, same name) is left alone. Works with no state file at
        all, which is every workspace launched before this fix."""
        a, b = _repo(self.tmp_path, "wsA"), _repo(self.tmp_path, "wsB")
        lane_a = {"sessionId": "laneA", "id": "laneA", "kind": "background", "name": "Lane 1",
                  "cwd": str(a)}
        agents = json.dumps([_advisor("advA", a), _advisor("advB", b), lane_a])
        done = _run(self.tmp_path, "--session", "t5", "--stop-advisor", STUB_AGENTS=agents,
                    STUB_PANE_PATHS=str(a), STUB_PANE_TARGET="t5-advisor")
        assert done.returncode == 0, done.stderr
        assert _stopped(self.tmp_path) == ["stop advA"]
        # the sessions the SCOPE excluded are named (never silently dropped); this workspace's own
        # in-scope Lane 1, which --stop-advisor simply does not target, is not "outside" it
        assert "left 1 lane-named background session(s) outside this workspace's scope: wsB" in done.stderr


    def test_stop_advisor_matches_through_a_lane_worktree_pane_path(self):
        main, lane2 = _repo(self.tmp_path, "wsA"), _repo(self.tmp_path, "wsA-lane2")
        agents = json.dumps([_advisor("advA", main), _advisor("advB", _repo(self.tmp_path, "wsB"))])
        done = _run(self.tmp_path, "--session", "t5c", "--stop-advisor", STUB_AGENTS=agents,
                    STUB_PANE_PATHS=str(lane2), STUB_PANE_TARGET="t5c-advisor")
        assert done.returncode == 0, done.stderr
        assert _stopped(self.tmp_path) == ["stop advA"]


    def test_stop_advisor_with_panes_outside_any_repository_matches_nothing_by_name(self):
        """A pane back at a shell in a non-repository directory must not become a scope root."""
        a = _repo(self.tmp_path, "wsA")
        plain = self.tmp_path / "plain"
        plain.mkdir()
        done = _run(self.tmp_path, "--session", "t5b", "--stop-advisor",
                    STUB_AGENTS=json.dumps([_advisor("advA", a)]), STUB_PANE_PATHS=str(plain),
                    STUB_PANE_TARGET="t5b-advisor")
        assert done.returncode == 0, done.stderr
        assert "no repository under this workspace's panes" in done.stderr
        assert _stopped(self.tmp_path) == []


    def test_the_detach_hook_stops_the_lanes_before_it_kills_the_tmux_sessions(self):
        """Teardown derives its scope from the live panes, so the hook must read them first:
        `--stop-lanes` has to run before `tmux kill-session` in the hook's shell string."""
        line = next(l for l in SCRIPT.read_text().splitlines() if l.strip().startswith("cleanup_shell="))
        assert 0 <= line.index("--stop-lanes") < line.index("tmux kill-session")
        advisor = next(l for l in SCRIPT.read_text().splitlines() if l.strip().startswith("advisor_shell="))
        assert "kill-session" not in advisor  # the advisor hook's script stops, the caller kills afterward


    def test_pane_lookups_use_tmuxs_exact_session_target(self):
        """`-t NAME` prefix-matches (`lanes` would also read `lanes-b`'s panes); the script must
        ask for `=NAME`. The stub answers only an exact `=NAME`, so a bare name finds no panes,
        no scope, and stops nothing by name."""
        a = _repo(self.tmp_path, "wsA")
        agents = json.dumps([_advisor("advA", a)])
        wrong = _run(self.tmp_path, "--session", "t9", "--stop-advisor", STUB_AGENTS=agents,
                     STUB_PANE_PATHS=str(a), STUB_PANE_TARGET="t9-adv")  # a prefix of the real name
        assert _stopped(self.tmp_path) == [] and "no repository under this workspace's panes" in wrong.stderr
        right = _run(self.tmp_path, "--session", "t9", "--stop-advisor", STUB_AGENTS=agents,
                     STUB_PANE_PATHS=str(a), STUB_PANE_TARGET="t9-advisor")
        assert right.returncode == 0 and _stopped(self.tmp_path) == ["stop advA"]


    def test_every_destructive_tmux_session_target_is_exact_anchored(self):
        """An enumerating check, not a per-site string test: a third unanchored site of this class
        (pass 2's finding was the second) cannot hide, and a tmux command nobody classified fails."""
        text = SCRIPT.read_text()
        seen = set()
        for pattern in (_SHELL_TARGET, _PY_TARGET):
            for match in pattern.finditer(text):
                command, target = match.group("cmd"), match.group("target").strip().strip('"')
                seen.add(command)
                if command in _ANCHORED:
                    assert target.startswith("="), f"unanchored `{command} -t {target}`"
        assert seen & _ANCHORED >= {"kill-session", "has-session", "set-hook", "list-panes"}, seen
        assert not (seen - _ANCHORED - _ATTACH_ALLOWLIST), seen - _ANCHORED - _ATTACH_ALLOWLIST


    def test_every_anchored_target_the_script_uses_is_accepted_by_real_tmux(self):
        """The stub tmux accepts any target, which is how `set-hook -t =NAME` shipped: real tmux
        answers `no such session: =NAME` for that form (target-session for set-hook wants `=NAME:`),
        the launcher died under `set -e` before attaching, and no workspace could launch. Run each
        `-t` target the script passes, with its variables filled in, against a real private tmux."""
        if shutil.which("tmux") is None:
            self.skipTest("tmux not installed")
        env = {**os.environ, "TMUX_TMPDIR": self._socket_dir()}
        env.pop("TMUX", None)

        def tmux(*argv):
            return subprocess.run(["tmux", "-L", "t2258real", *argv], env=env, capture_output=True, text=True)

        assert tmux("new-session", "-d", "-s", "wsreal", "sleep", "60").returncode == 0
        try:
            text = SCRIPT.read_text()
            argv_for = {"set-hook": lambda t: ["set-hook", "-t", t, "client-detached", ""],
                        "has-session": lambda t: ["has-session", "-t", t],
                        "list-panes": lambda t: ["list-panes", "-s", "-t", t],
                        "list-clients": lambda t: ["list-clients", "-t", t]}
            tried = set()
            for pattern in (_SHELL_TARGET, _PY_TARGET):
                for match in pattern.finditer(text):
                    command = match.group("cmd")
                    if command not in argv_for:
                        continue
                    target = match.group("target").strip().strip('"')
                    target = re.sub(r"\$\{?(advisor_|l1b_)?session\}?", "wsreal", target)
                    target = re.sub(r'"\s*\+\s*s\b|^=" \+ s|" \+ s', "wsreal", target)
                    if "$" in target or "+" in target:
                        target = "=wsreal"  # the Python helpers build `"=" + s`; same form
                    result = tmux(*argv_for[command](target))
                    assert result.returncode == 0, f"real tmux rejects `{command} -t {target}`: {result.stderr.strip()}"
                    tried.add(command)
            assert tried >= {"set-hook", "has-session", "list-panes"}, tried
        finally:
            tmux("kill-server")


    def test_set_window_titles_sets_both_titles_on_real_tmux(self):
        """hrse#2261 AC1/AC3: run the script's own `set_window_titles` against a private tmux server
        and read the session options back, so the target form and the strings are checked by tmux."""
        if shutil.which("tmux") is None:
            self.skipTest("tmux not installed")
        env = _tmux_env(self._socket_dir())
        match = re.search(r"^set_window_titles\(\) \{\n(?P<body>.*?)\n\}$", SCRIPT.read_text(), re.S | re.M)
        assert match, "set_window_titles() not found in the launcher"

        def tmux(*argv):
            return subprocess.run(["tmux", "-L", "t2261real", *argv], env=env, capture_output=True, text=True)

        for name in ("wsreal", "wsreal-advisor"):
            assert tmux("new-session", "-d", "-s", name, "sleep", "60").returncode == 0
        try:
            script = ('tmux() { command tmux -L t2261real "$@"; }\n'
                      'session=wsreal; advisor_session=wsreal-advisor\n'
                      f'set_window_titles() {{\n{match.group("body")}\n}}\nset_window_titles\n')
            run = subprocess.run(["bash", "-c", script], env=env, capture_output=True, text=True)
            assert run.returncode == 0, run.stderr
            for name, title in (("wsreal", "Harmonic Forge - 3-Lane Protocol"),
                                ("wsreal-advisor", "Harmonic Forge - Advisor")):
                on = tmux("show-options", "-v", "-t", f"={name}:", "set-titles")
                string = tmux("show-options", "-v", "-t", f"={name}:", "set-titles-string")
                assert on.stdout.strip() == "on", (name, on.stderr)
                assert string.stdout.strip() == title, (name, string.stderr)
        finally:
            tmux("kill-server")


    def test_both_launch_paths_set_the_window_titles(self):
        """hrse#2261 AC2: the re-attach path (the one an operator hits on a second launch) and the
        fresh-launch path each call set_window_titles after the hooks are installed."""
        text = SCRIPT.read_text()
        reattach = text[text.index('if tmux has-session -t "=$session"'):]
        reattach = reattach[:reattach.index("  attach_or_switch\n  exit 0")]
        assert "set_window_titles" in reattach, "re-attach path does not relabel"
        fresh = text[text.index("created_advisor=1"):text.index("launch_advisor_window\n\n# Record each lane")]
        assert "set_window_titles" in fresh, "fresh-launch path does not relabel"


    def test_a_failing_title_option_never_stops_the_launch(self):
        """hrse#2261 pitch finding: the launcher runs under `set -e` and an ERR trap that kills both
        sessions, so a cosmetic option failing must not propagate."""
        match = re.search(r"^set_window_titles\(\) \{\n.*?\n\}$", SCRIPT.read_text(), re.S | re.M)
        assert match
        bin_dir = _stub_path(self.tmp_path, tmux="exit 1")
        script = ("set -euo pipefail\nsession=s; advisor_session=a\n" + match.group(0)
                  + "\nset_window_titles\necho reached-after")
        run = subprocess.run(["bash", "-c", script], env={"PATH": f"{bin_dir}:/usr/bin:/bin", "HOME": str(self.tmp_path),
                                  # harmonic-forge#1114: keep the run's temp root.
                                  **{k: v for k, v in os.environ.items() if k in ("TMPDIR", "TMP", "TEMP")}},
                             capture_output=True, text=True)
        assert run.returncode == 0 and "reached-after" in run.stdout, run.stderr


    def test_the_advisor_window_is_opened_with_the_window_title_as_its_tab_title(self):
        """hrse#2261: Konsole's default tab format ignores the title tmux sends via `set-titles`;
        `-p tabtitle=%w` on the window the launcher itself creates makes it show that title."""
        text = SCRIPT.read_text()
        advisor = text[text.index("launch_advisor_window() {"):text.index("reap_stale_belt_locks() {")]
        # The launch command itself, not the comment above it, which also names the flag.
        assert re.search(r"^\s*\( env -u TMUX konsole --desktopfile lanes-claude-advisor[^\n]*-p tabtitle=%w",
                         advisor, re.M), "the advisor konsole launch line lacks -p tabtitle=%w"
        assert "tmux attach-session -t \"$advisor_session\"" in advisor


    def test_the_launcher_makes_no_konsole_dbus_calls(self):
        """Operator ruling 2026-10-07: titles come from tmux; a window title must not require
        reading, rewriting or restoring state in a terminal the launcher does not own."""
        run = subprocess.run(["git", "grep", "-n", "-i", "-e", "qdbus", "-e", "KONSOLE_DBUS", "--",
                              "tools/lane/lanes-claude"], cwd=SCRIPT.parent.parent.parent,
                             capture_output=True, text=True)
        assert run.returncode == 1 and run.stdout == "", run.stdout

    # harmonic-forge#2086: a relaunch restarts the lane panes that have no running agent.

    def _wait(self, check, what: str):
        deadline = time.monotonic() + 15
        while time.monotonic() < deadline:
            value = check()
            if value:
                return value
            time.sleep(0.05)
        self.fail(f"timed out waiting for {what}")

    def _workspace(self):
        """Lane 1 stopped at its prompt, Lane 2 running, Lane 3 (in a second window) stopped and
        moved on to a shell in another directory, a pane split by hand, and a lane pane whose shell
        was replaced by a program with no child; plus a second session whose name starts with the
        first's. Built from the launcher's own pane commands, on a private tmux server."""
        if shutil.which("tmux") is None:
            self.skipTest("tmux not installed")
        log = self.tmp_path / "lanes.log"
        record = f'echo "$(basename "$0")|$LANE_PANE_TITLE|$PWD" >> {log}\n'
        stubs = self.tmp_path / "lanebin"
        stubs.mkdir()
        _exe(stubs / "lane1", record + "exit 1\n")
        _exe(stubs / "lane2", record + "sleep 300\n")
        _exe(stubs / "lane3", record + "exit 1\n")
        env = {**_tmux_env(self._socket_dir()), "PATH": f"{stubs}:{os.environ['PATH']}", "SHELL": "/bin/bash"}

        def tmux(*argv):
            return subprocess.run(["tmux", "-L", "t2086real", "-f", "/dev/null", *argv], env=env,
                                  capture_output=True, text=True)

        self.addCleanup(tmux, "kill-server")
        lanes = {name: next(c for c, kind in _pane_commands() if kind == "lane" and f"{name} --agent" in c)
                 for name in ("lane1", "lane2", "lane3")}
        for name in ("d1", "d2", "d3"):
            (self.tmp_path / name).mkdir()
        cwd = {f"lane{n}": str(self.tmp_path / f"d{n}") for n in (1, 2, 3)}
        fmt = ("-P", "-F", "#{pane_id}")
        made = [tmux("new-session", "-d", *fmt, "-x", "200", "-y", "50", "-s", "ws", "-c", cwd["lane1"], lanes["lane1"]),
                tmux("split-window", "-d", *fmt, "-t", "=ws:", "-c", cwd["lane2"], lanes["lane2"]),
                tmux("new-window", "-d", *fmt, "-t", "=ws:", "-c", cwd["lane3"], lanes["lane3"]),
                tmux("split-window", "-d", *fmt, "-t", "=ws:", "exec bash --norc"),
                tmux("new-session", "-d", *fmt, "-s", "ws-lane1b", "-c", cwd["lane1"], lanes["lane1"]),
                tmux("split-window", "-d", *fmt, "-t", "=ws:", "-c", cwd["lane3"], lanes["lane3"])]
        for done in made:
            assert done.returncode == 0, done.stderr
        ids = dict(zip(("lane1", "lane2", "lane3", "hand", "other", "replaced"), (d.stdout.strip() for d in made)))

        def text(name):
            return tmux("capture-pane", "-p", "-t", ids[name]).stdout

        def pid(name):
            return tmux("display-message", "-p", "-t", ids[name], "#{pane_pid}").stdout.strip()

        def childless(name):
            return subprocess.run(["pgrep", "-P", pid(name)], capture_output=True).returncode == 1

        for name in ("lane1", "lane3", "other", "replaced"):
            self._wait(lambda: "Press Enter" in text(name) and childless(name), f"{name} to stop")
        tmux("send-keys", "-t", ids["lane3"], "Enter")
        tmux("send-keys", "-t", ids["lane3"], "cd /", "Enter")
        self._wait(lambda: tmux("display-message", "-p", "-t", ids["lane3"], "#{pane_current_path}").stdout.strip()
                   == "/" and childless("lane3"), "lane3's shell to change directory")
        tmux("send-keys", "-t", ids["replaced"], "Enter")
        tmux("send-keys", "-t", ids["replaced"], "exec sleep 300", "Enter")
        self._wait(lambda: tmux("display-message", "-p", "-t", ids["replaced"], "#{pane_current_command}").stdout.strip()
                   == "sleep" and childless("replaced"), "the replaced shell")
        self._wait(lambda: not childless("lane2"), "lane2 to run")
        self._wait(lambda: childless("hand"), "the hand-split shell to settle")
        self._wait(lambda: log.exists() and len(log.read_text().splitlines()) == 5, "the first launches")
        log.write_text("")
        return env, ids, pid, log, cwd

    def _restart(self, env, session="ws", prelude="", **extra):
        """Run the launcher's function as the launcher does, under `set -euo pipefail`."""
        script = ('set -euo pipefail\ntmux() { command tmux -L t2086real "$@"; }\n' + prelude
                  + _function("restart_agentless_lane_panes")
                  + f'\nrestart_agentless_lane_panes "{session}"\necho reached-after\n')
        return subprocess.run(["bash", "-c", script], env={**env, **extra}, capture_output=True, text=True,
                              timeout=60)

    def _assert_only_the_stopped_lanes_restart(self, **locale):
        env, ids, pid, log, cwd = self._workspace()
        before = {name: pid(name) for name in ids}
        done = self._restart(env, **locale)
        assert done.returncode == 0 and "reached-after" in done.stdout, done.stderr
        after = {name: pid(name) for name in ids}
        assert {n for n in ids if after[n] != before[n]} == {"lane1", "lane3"}, (before, after)
        for name in ("lane1", "lane3"):
            assert f"restarted a lane pane that had no running agent ({ids[name]})" in done.stdout
        lines = self._wait(lambda: len(log.read_text().splitlines()) == 2 and log.read_text(), "the restarts")
        assert set(lines.splitlines()) == {f"lane1|vh:lane1 - X Y|{cwd['lane1']}", f"lane3||{cwd['lane3']}"}

    def test_a_relaunch_restarts_only_the_stopped_lanes(self):
        """AC1, AC2, AC4: original command, title and directory; the running lane, the pane split by
        hand, the lane pane whose shell an `exec` replaced and the session whose name merely starts
        the same keep their processes."""
        self._assert_only_the_stopped_lanes_restart()

    def test_a_relaunch_restarts_the_stopped_lanes_under_the_c_locale(self):
        """tmux rewrites a tab in `-F` output under LC_ALL=C, which would match no pane."""
        self._assert_only_the_stopped_lanes_restart(LC_ALL="C")

    def test_a_pane_that_cannot_be_checked_is_left_alone(self):
        """AC3: ps failing, or not seeing the pane's own process, is not "no agent"."""
        env, ids, pid, _log, _cwd = self._workspace()
        before = {name: pid(name) for name in ids}
        for stub in ("return 2", "return 0", "echo 999999999"):
            done = self._restart(env, prelude=f"ps() {{ {stub}; }}\n")
            assert done.returncode == 0 and "reached-after" in done.stdout, done.stderr
            assert "restarted" not in done.stdout, stub
            assert {name: pid(name) for name in ids} == before, stub

    def test_an_agent_whose_wrapper_was_killed_is_left_alone(self):
        """AC2: the agent is then no child of the pane's shell, but is still on its terminal."""
        env, ids, pid, log, _cwd = self._workspace()
        before = pid("lane2")
        wrapper = subprocess.run(["pgrep", "-P", before], capture_output=True, text=True).stdout.strip()
        self._wait(lambda: subprocess.run(["pgrep", "-P", wrapper], capture_output=True).returncode == 0,
                   "the agent to start")
        subprocess.run(["kill", "-9", wrapper], check=True)
        self._wait(lambda: subprocess.run(["pgrep", "-P", before], capture_output=True).returncode == 1,
                   "the wrapper to be gone")
        done = self._restart(env)
        assert done.returncode == 0 and "reached-after" in done.stdout, done.stderr
        assert pid("lane2") == before and f"({ids['lane2']})" not in done.stdout
        # The two restarted lanes write here; a write during cleanup would fail the test.
        self._wait(lambda: len(log.read_text().splitlines()) == 2, "the restarts")

    def test_a_failed_restart_is_reported_and_the_rest_go_on(self):
        """AC3: under `set -e`, one refused pane must not stop the attach or the next pane."""
        bin_dir = _stub_path(self.tmp_path, ps='echo "${4#/dev/pts/}"', tmux=(
            'case "$1" in\n'
            "  list-panes) echo '%1 11 /dev/pts/11 bash lane1 --agent claude; rc=x'; echo '%2 22 /dev/pts/22 bash lane2 --agent claude; rc=x';;\n"
            '  respawn-pane) [ "$4" = "%2" ];;\nesac'))
        script = ("set -euo pipefail\n" + _function("restart_agentless_lane_panes")
                  + "\nrestart_agentless_lane_panes ws\necho reached-after\n")
        done = subprocess.run(["bash", "-c", script], env={**os.environ, "PATH": f"{bin_dir}:/usr/bin:/bin"},
                              capture_output=True, text=True, timeout=60)
        assert done.returncode == 0 and "reached-after" in done.stdout, done.stderr
        assert "could not restart lane pane %1" in done.stderr
        assert "restarted a lane pane that had no running agent (%2)" in done.stdout
        assert "(%1)" not in done.stdout

    def _reattach_calls(self, l1b_dir: str, existing: str) -> list:
        """Run the script's own re-attach branch with every function it calls recorded."""
        names = ("restart_agentless_lane_panes", "create_l1b_session", "pin_advisor_title",
                 "install_workspace_cleanup_hooks", "set_window_titles", "launch_advisor_window",
                 "launch_l1b_window")
        stubs = "".join(f'{n}() {{ echo "CALL {n} $*"; }}\n' for n in names)
        script = ("set -euo pipefail\n"
                  'tmux() { [ "$1" = has-session ] || return 0; case " $EXISTING " in *" ${3#=} "*) ;; *) return 1;; esac; }\n'
                  + stubs + "session=ws; advisor_session=ws-advisor; l1b_session=ws-lane1b\n"
                  "advisor_dir=/; advisor_label=advisor\n" + _reattach_branch())
        done = subprocess.run(["bash", "-c", script], capture_output=True, text=True, timeout=60,
                              env={**os.environ, "l1b_dir": l1b_dir, "EXISTING": existing})
        assert done.returncode == 0, done.stderr
        return [line[5:].strip() for line in done.stdout.splitlines() if line.startswith("CALL ")]

    def test_the_reattach_branch_checks_the_lanes_and_an_existing_second_lane1(self):
        """AC1: never a second Lane 1 this same run created, whose wrapper may not have started."""
        call = "restart_agentless_lane_panes"
        both = self._reattach_calls("/x", "ws ws-advisor ws-lane1b")
        assert [c for c in both if call in c] == [f"{call} ws", f"{call} ws-lane1b"], both
        assert "create_l1b_session" not in both
        created = self._reattach_calls("/x", "ws ws-advisor")
        assert [c for c in created if call in c] == [f"{call} ws"] and "create_l1b_session" in created, created
        without = self._reattach_calls("", "ws ws-advisor ws-lane1b")
        assert [c for c in without if call in c] == [f"{call} ws"], without

    def test_every_lane_pane_command_is_recognized_and_the_advisors_is_not(self):
        """AC1/AC2: the function finds a lane pane by the command text written elsewhere in the script."""
        commands = _pane_commands()
        text = SCRIPT.read_text()
        assert len(commands) == text.count("read -r; exec bash"), commands  # a new pane must be classified
        assert [kind for _c, kind in commands].count("lane") == 4
        case = re.search(r'^\s*case "\$start" in .*esac$', _function("restart_agentless_lane_panes"), re.M).group(0)
        # A pane made by hand can run a lane too; only the launcher's own text counts.
        for command, kind in [*commands, ("cd /project; lane1 --agent claude; exec bash", "by hand")]:
            script = f'for start in "$1"; do\n{case}\necho lane\ndone'
            done = subprocess.run(["bash", "-c", script, "_", command], capture_output=True, text=True, check=True)
            assert (done.stdout.strip() == "lane") == (kind == "lane"), command

    def test_the_reattach_message_no_longer_says_agents_are_never_relaunched(self):
        """AC4. Nor that an unnamed pane is running: one that could not be checked is skipped too."""
        assert "without relaunching agents" not in SCRIPT.read_text()
        assert "Any lane pane not named above was left as it was." in _reattach_branch()


if __name__ == "__main__":
    unittest.main()
