#!/usr/bin/env python3
"""The one source of the exact tool calls that arm belt-and-suspenders
(harmonic-forge#659).

On 2026-09-14 a lane armed the protocol wrong for the second time after the
canonical table existed (#651): it paraphrased the `/loop` prompt, froze it into
a `CronCreate` job, and armed the retired account-wide repo-wide sweep the
skill's own prose told it to. Every one of those was a lane re-deriving a call from prose.
So the calls are no longer prose. This script prints them for `$LANE`, the
skill says "make exactly these calls", and `tools/hooks/enforce_belt_arming.py`
denies any other arming call, quoting this script's output.

Usage:
    python3 ~/harmonic-forge/tools/lane/belt_plan.py

Prints a JSON object:
    monitor  -- the `Monitor` tool input: command, description, timeout_ms.
                The command is built from `watch_lane_posts.CANONICAL_BELTS`,
                never retyped here.
    loop     -- the `Skill` tool input: {"skill": "loop", "args": ...}, i.e.
                the literal `/loop 30m proactively find work to do`.
    report   -- what to report once both are armed.
    reaped   -- pids of this claude process's earlier-conversation watchers of
                the same scope that the plan stopped (harmonic-forge#1844);
                `reap_survivors`, only when non-empty, those still alive.

Exits 2 when `LANE` is not 1, 2 or 3: no lane means no protocols. Exits 2 too
when the current directory belongs to no onboarded project: the Monitor command
carries the session checkout's `--workspace` (harmonic-forge#917), and a belt
with no workspace would watch every workspace's repos.
"""
from __future__ import annotations

import argparse
import json
import os
import shlex
import signal
import subprocess
import sys
import tempfile
import time
from pathlib import Path
from typing import Any

sys.path.insert(0, str(Path(__file__).resolve().parent.parent / "gh"))
from watch_lane_posts import (  # noqa: E402
    CANONICAL_BELTS, MONITOR_LIFETIME_S, PLUGIN_BELTS,
    _nearest_session_pid, _process_start_time, _proc_alive)
import staleness_ff  # noqa: E402  (on sys.path via the insert above)
from manifest import ManifestError  # noqa: E402  (on sys.path via watch_lane_posts)
from manifest_identity import repo_for_path_or_none, workspace_for  # noqa: E402

LANES = ("1", "2", "3")

#: The script path exactly as the Monitor command spells it. `~` is expanded by
#: the shell the Monitor runs in; the hook accepts `$HOME` and the absolute
#: path as equivalent spellings.
WATCHER = "~/harmonic-forge/tools/gh/watch_lane_posts.py"

#: Monitor's own maximum (`timeout_ms` above 1800000 is capped to it).
#:
#: harmonic-forge#680: DERIVED, not declared. The poller holds the same number
#: as `--deadline-seconds` and refuses to schedule a sleep past it; two
#: independently-maintained numbers is exactly what produced that defect (a
#: 3000s backoff cap inside an 1800s container, with nothing checking them
#: together).
MONITOR_TIMEOUT_MS = MONITOR_LIFETIME_S * 1000

LOOP_SKILL = "loop"
LOOP_ARGS = "30m proactively find work to do"
#: Lane 1's per-tick reads: the precheck telemetry report (harmonic-forge#1448
#: AC4), then the lane's own task-list entries it owes (harmonic-forge#1477).
#: Then the stale temp-dir sweep (#1600), then the pending UI plan grant sweep
#: (harmonic-forge#1453), then the merge grants not on GitHub yet
#: (harmonic-forge#2242). harmonic-forge#1929: five commands, each run as its own
#: call in this order (precheck lint rule 6 refuses a chain of state-changing
#: steps), and a failure in one never skips the rest.
TICK_COMMANDS: tuple[str, ...] = (
    "python3 ~/harmonic-forge/tools/precheck/gate_report.py --new-cases --mark-seen",
    "python3 ~/harmonic-forge/tools/lane/tick_scan.py",
    "python3 ~/harmonic-forge/tools/lane/tmp_sweep.py",
    "python3 ~/harmonic-forge/tools/gh/ui_grant.py sweep",
    "python3 ~/harmonic-forge/tools/gh/merge_grant.py sync",
)


#: harmonic-forge#1746: the lane plugin's belt monitor, as `tools/routing/mod/
#: .claude-plugin/plugin.json` declares it (a test pins the two together). The
#: launcher loads that plugin for every Claude lane session and exports
#: `LANE_ROUTE_MOD=1`, so that variable says the plugin monitor exists.
PLUGIN_MONITOR_DESCRIPTION = "Lane belt"
WATCHER_PATH = Path(__file__).resolve().parent.parent / "gh" / "watch_lane_posts.py"
PLUGIN_LOG_DIR = Path.home() / ".claude" / "state" / "belt"


def checkout_repo(cwd: str | Path) -> str | None:
    """The registered repo owning `cwd`, resolved the way `workspace_for` resolves
    a workspace: a checkout or lane worktree directly, a per-issue worktree
    through git's common dir (its parent is the main checkout). None on a miss."""
    repo = repo_for_path_or_none(cwd)
    if repo is not None:
        return repo
    try:
        result = subprocess.run(["git", "-C", str(cwd), "rev-parse", "--path-format=absolute",
                                 "--git-common-dir"], capture_output=True, text=True, timeout=10)
    except (OSError, subprocess.SubprocessError):
        return None
    if result.returncode != 0 or not result.stdout.strip():
        return None
    return repo_for_path_or_none(Path(result.stdout.strip()).parent)


def lane1_scope(cwd: str | Path) -> str | None:
    """Lane 1's plugin belt scope (D15a): the checkout's own repo when the belt table
    has a scoped entry for it; otherwise None, the unscoped workspace belt. A
    workspace whose repos are on an account outside the belt's `--account-repos`
    (leasepal) has no scoped entries, and its only belt is the unscoped one, which
    contends with nothing there."""
    own = checkout_repo(cwd)
    if own is not None and any(e.get("repo") == own for e in PLUGIN_BELTS.get("1", [])):
        return own
    return None


def route_mod_loaded() -> bool:
    return os.environ.get("LANE_ROUTE_MOD") == "1"


def resolve_repo(lane: str, repo: str | None, cwd: str | Path) -> str | None:
    """The belt scope this session arms, under the plugin (harmonic-forge#1746).

    Without the plugin, `repo` as given. With it: Lane 1 with no `--repo` is the
    plugin belt's own scope (`lane1_scope`: operator D15a, an unscoped Lane 1 belt
    beside the plugin's scoped one would contend for the workspace lock); Lanes 2/3
    refuse `--repo` (the plugin holds their unscoped belt's exclusive workspace lock).
    Raises ValueError naming the refusal.
    """
    if not route_mod_loaded():
        return repo
    if lane == "1":
        return repo if repo is not None else lane1_scope(cwd)
    if repo is not None:
        raise ValueError(f"Lane {lane}'s belt runs unscoped as the lane plugin's monitor, "
                         "so --repo would contend for its workspace lock (harmonic-forge#1746)")
    return None


def plugin_belt(lane: str, workspace: str, cwd: str | Path) -> dict[str, Any] | None:
    """The `PLUGIN_BELTS` entry the plugin monitor runs in this checkout: Lane 1
    the checkout's own repo (D15a), Lanes 2/3 the unscoped workspace belt."""
    repo = lane1_scope(cwd) if lane == "1" else None
    for entry in PLUGIN_BELTS.get(lane, []):
        if entry["workspace"] == workspace and entry.get("repo") == repo:
            return entry
    return None


#: How long `belt_plan.py` waits for the plugin supervisor's claim before it
#: prints the harness `Monitor` call (N1): on a first arm the plugin monitor
#: starts on the same skill run, beside this script.
PLUGIN_CLAIM_WAIT_S = 5.0
PLUGIN_CLAIM_POLL_S = 0.2


def claim_path(lane: str, workspace: str, repo: str | None) -> Path:
    """The scope-keyed supervisor claim for one plugin belt."""
    scope = (repo or "all").replace("/", "__")
    return PLUGIN_LOG_DIR / f"plugin-claim-l{lane}-{workspace}-{scope}.json"


def write_claim(lane: str, workspace: str, repo: str | None) -> Path:
    """harmonic-forge#1746 (S4, N1): record the supervisor that serves this belt.

    The supervisor is this process's parent (`os.getppid()`), the plugin's shell
    loop, stable across its exit-75 restarts, with its start time so a reused
    pid never reads as it; and its session, the nearest `claude` ancestor.
    Atomic: a temp file renamed into place."""
    supervisor = os.getppid()
    body = json.dumps({"supervisor_pid": supervisor,
                       "supervisor_start": _process_start_time(supervisor),
                       "session_pid": _nearest_session_pid(),
                       "lane": lane, "workspace": workspace, "repo": repo})
    path = claim_path(lane, workspace, repo)
    path.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp = tempfile.mkstemp(dir=path.parent, prefix=path.name + ".")
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as handle:
            handle.write(body)
        os.replace(tmp, path)
    except BaseException:
        Path(tmp).unlink(missing_ok=True)
        raise
    return path


def claim_is_live(lane: str, workspace: str, repo: str | None) -> bool:
    """True when this scope's claim names a live supervisor (pid and start time
    both match) in the caller's own session. Anything unreadable is not live."""
    try:
        claim = json.loads(claim_path(lane, workspace, repo).read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return False
    if not isinstance(claim, dict):
        return False
    pid, start, session = (claim.get("supervisor_pid"), claim.get("supervisor_start"),
                           claim.get("session_pid"))
    if not isinstance(pid, int) or start is None or session is None:
        return False
    if not _proc_alive(pid) or _process_start_time(pid) != start:
        return False
    return session == _nearest_session_pid()


def wait_for_claim(lane: str, workspace: str, repo: str | None) -> bool:
    """`claim_is_live`, retried for up to `PLUGIN_CLAIM_WAIT_S`."""
    deadline = time.monotonic() + PLUGIN_CLAIM_WAIT_S
    while True:
        if claim_is_live(lane, workspace, repo):
            return True
        if time.monotonic() >= deadline:
            return False
        time.sleep(PLUGIN_CLAIM_POLL_S)


def exec_plugin_monitor(cwd: str | Path) -> int:
    """`--exec-plugin-monitor`: become the plugin monitor's watcher, or say why not.

    A miss prints one stdout line (which reaches the session) and exits 1 (the
    harness's failure notice), so the skill arms the harness fallback. Stderr goes
    to a log before the exec: the watcher writes there every poll, and that must
    never become a wake, whatever the plugin monitor does with stderr."""
    lane = os.environ.get("LANE", "")
    entry = workspace = None
    if not staleness_ff.plugin_mode():
        reason = (f"{staleness_ff.PLUGIN_MONITOR_ENV}=1 is not set; only the lane "
                  "plugin's supervisor runs this")
    else:
        try:
            workspace = workspace_for(Path(cwd))
            entry = plugin_belt(lane, workspace, cwd)
            reason = None if entry else f"no plugin belt for LANE={lane!r} in this checkout"
        except (ManifestError, KeyError) as exc:
            entry, reason = None, str(exc)
    if entry is not None:
        # Served-ness is this claim (S4): written before the exec, so it is in
        # place while the watcher still fetches and takes its lock.
        try:
            write_claim(lane, workspace, entry.get("repo"))
        except OSError as exc:
            entry, reason = None, f"the supervisor claim could not be written ({exc})"
    if entry is None:
        print(f"belt-plugin-monitor: not started: {reason}; arm with belt_plan.py --fallback",
              flush=True)
        return 1
    scope = (entry.get("repo") or "all").replace("/", "__")
    PLUGIN_LOG_DIR.mkdir(parents=True, exist_ok=True)
    log_fd = os.open(PLUGIN_LOG_DIR / f"plugin-l{lane}-{workspace}-{scope}.log",
                     os.O_WRONLY | os.O_CREAT | os.O_APPEND, 0o600)
    os.dup2(log_fd, 2)
    os.close(log_fd)
    os.execv(sys.executable, [sys.executable, str(WATCHER_PATH), *entry["argv"]])
    return 1  # not reached


def monitor_command(lane: str, workspace: str, repo: str | None = None) -> str:
    """The canonical Monitor command for `lane` in `workspace`, from `CANONICAL_BELTS`;
    with `repo`, that repo's scoped entry (harmonic-forge#1199).

    Raises KeyError for an invalid lane, an undeclared workspace, or a repo
    outside the workspace.
    """
    for entry in CANONICAL_BELTS[lane]:
        if entry["workspace"] == workspace and entry.get("repo") == repo:
            return "python3 " + WATCHER + " " + " ".join(entry["argv"])
    raise KeyError(f"{repo} in {workspace}" if repo else workspace)


def loop_call(lane: str) -> dict[str, str]:
    """The `/loop` suspenders call; the same in every workspace (harmonic-forge#917)."""
    if lane not in LANES or lane not in CANONICAL_BELTS:
        raise KeyError(lane)
    return {"skill": LOOP_SKILL, "args": LOOP_ARGS}


def canonical_calls(lane: str, workspace: str, repo: str | None = None) -> dict[str, Any]:
    """The exact arming calls for `lane` in `workspace`.

    Raises KeyError for an invalid lane or a workspace `projects.toml` does not declare.
    """
    loop = loop_call(lane)
    calls: dict[str, Any] = {
        "monitor": {
            "command": monitor_command(lane, workspace, repo),
            "description": f"Lane {lane} belt ({workspace})" if repo is None
                           else f"Lane {lane} belt ({workspace}, {repo})",
            "timeout_ms": MONITOR_TIMEOUT_MS,
        },
        "loop": loop,
        "report": (
            f"LANE={lane} armed: monitor task id <id from Monitor>, loop job id "
            "<id from /loop>. Then stop. When the Monitor expires, re-arm the "
            "same Monitor call unchanged. Never ask the operator whether to stop."
        ),
    }
    # Sticky-wicket PATCH (harmonic-forge#1746, issuecomment-7426011539): the
    # suspenders tick's staleness read, built from the same lane, workspace and
    # scope as the monitor, so the skill runs it as given and never derives
    # `--scope` from a typed `--repo` or from the description's display text.
    calls["heartbeat"] = heartbeat_command(lane, workspace, repo)
    if lane == "1":
        calls["tick"] = list(TICK_COMMANDS)
    return calls


def heartbeat_command(lane: str, workspace: str, repo: str | None = None) -> str:
    """The `belt_heartbeat.py read` command for this belt (exit 1 is stale)."""
    command = (f"python3 ~/harmonic-forge/tools/lane/belt_heartbeat.py read "
               f"--lane {lane} --workspace {workspace}")
    return command + (f" --scope {repo}" if repo else "")


#: harmonic-forge#1844: the seam every test that runs the real `main()` closes,
#: so no test reads the real `/proc` for a target or signals a real process.
REAP_ENABLED = os.environ.get("BELT_PLAN_NO_REAP") != "1"
REAP_POLL_S = 0.2


def _proc_cmdline(proc_root: str | Path, pid: int) -> list[str] | None:
    """`<proc_root>/<pid>/cmdline` split on NUL, the trailing empty item dropped."""
    try:
        raw = (Path(proc_root) / str(pid) / "cmdline").read_bytes()
    except OSError:
        return None
    parts = raw.decode("utf-8", errors="replace").split("\0")
    if parts and parts[-1] == "":
        parts.pop()
    return parts


def _proc_session_id(proc_root: str | Path, pid: int) -> str | None:
    """The `CLAUDE_CODE_SESSION_ID` in `<proc_root>/<pid>/environ`, or None."""
    try:
        raw = (Path(proc_root) / str(pid) / "environ").read_bytes()
    except OSError:
        return None
    for item in raw.split(b"\0"):
        if item.startswith(b"CLAUDE_CODE_SESSION_ID="):
            return item.split(b"=", 1)[1].decode("utf-8", errors="replace") or None
    return None


def reap_stale_watchers(command, *, proc_root="/proc",
                        my_session=os.environ.get("CLAUDE_CODE_SESSION_ID"),
                        my_claude=None, session_pid=_nearest_session_pid,
                        start_time=_process_start_time, kill=os.kill,
                        wait_s=5.0) -> dict:
    """SIGTERM every watcher an earlier conversation of this `claude` process
    armed for the same lane, workspace and scope (harmonic-forge#1844).

    A target's identity is its argv[1:], which equals `command`'s (each `~`
    token expanded), with a python interpreter as argv[0]: argv[0] itself
    identifies nothing, since `staleness_ff._reexec` rewrites it to
    `sys.executable`. The plugin watcher is never a target because its argv
    lacks the `--deadline-seconds` pair. Its nearest `claude` ancestor is the
    caller's, and its `CLAUDE_CODE_SESSION_ID` is
    present and differs from the caller's, so the current conversation's own
    live belt is never one. Its cmdline and start time are re-read just before
    the signal; the window after that re-check is the accepted residual
    (`orphan_reap.py`'s REFORGE ruling, operator Q2). Waits up to `wait_s` for
    each signalled pid to exit, so the next Monitor finds the flock free.
    Returns `{"reaped": [...], "survivors": [...]}`.
    """
    empty: dict[str, list[int]] = {"reaped": [], "survivors": []}
    if not my_session:
        return empty
    my_claude = my_claude or session_pid(os.getpid())
    if my_claude is None:
        return empty
    want = [os.path.expanduser(t) for t in shlex.split(command)]
    try:
        entries = os.listdir(proc_root)
    except OSError:
        return empty
    candidates: list[tuple[int, int, list[str]]] = []
    for name in entries:
        if not name.isdigit():
            continue
        pid = int(name)
        if pid == os.getpid():
            continue
        # The start time first: every later read is bound to it by the
        # pre-signal re-check, so a pid reused between reads never pairs an
        # earlier process's session with the current one's start time.
        started = start_time(pid)
        if started is None:  # gone already, or its identity cannot be pinned
            continue
        argv = _proc_cmdline(proc_root, pid)
        # staleness_ff._reexec re-execs as [sys.executable, *sys.argv], so argv[0]
        # may be an absolute interpreter path; scope lives in argv[1:].
        if not (argv and argv[1:] == want[1:]
                and os.path.basename(argv[0]).startswith("python")):
            continue
        if session_pid(pid) != my_claude:
            continue
        other = _proc_session_id(proc_root, pid)
        if other is None or other == my_session:
            continue
        candidates.append((pid, started, argv))
    reaped: list[tuple[int, int]] = []
    for pid, started, argv in sorted(candidates):
        # Re-check immediately before the signal: a pid reused since selection
        # changes its start time or the argv it was selected with.
        if _proc_cmdline(proc_root, pid) != argv or start_time(pid) != started:
            continue
        try:
            kill(pid, signal.SIGTERM)
        except (ProcessLookupError, PermissionError, OSError):
            continue
        reaped.append((pid, started))
    deadline = time.monotonic() + wait_s
    pending = list(reaped)
    while True:
        pending = [(pid, started) for pid, started in pending if start_time(pid) == started]
        if not pending or time.monotonic() >= deadline:
            break
        time.sleep(REAP_POLL_S)
    return {"reaped": [pid for pid, _ in reaped], "survivors": [pid for pid, _ in pending]}


def main(argv: list[str] | None = None) -> int:
    # allow_abbrev=False: `--exec-p` must not reach `--exec-plugin-monitor` past
    # the arming hook's substring deny (harmonic-forge#1746, N6).
    parser = argparse.ArgumentParser(description="Print the canonical belt arming calls.",
                                     allow_abbrev=False)
    parser.add_argument("--repo", metavar="OWNER/REPO", default=None,
                        help="scope the belt to one repo in this workspace (harmonic-forge#1199)")
    mode = parser.add_mutually_exclusive_group()
    mode.add_argument("--fallback", action="store_true",
                      help="print the harness Monitor call even when the lane plugin's "
                           "monitor serves this belt (harmonic-forge#1746)")
    mode.add_argument("--exec-plugin-monitor", action="store_true",
                      help="the lane plugin's monitor command: exec the watcher for this "
                           "checkout's plugin belt (harmonic-forge#1746)")
    args = parser.parse_args(argv)
    if args.exec_plugin_monitor:
        return exec_plugin_monitor(Path.cwd())
    lane = os.environ.get("LANE", "")
    if lane not in LANES or lane not in CANONICAL_BELTS:
        print(
            f"belt_plan: LANE={lane!r} is not 1, 2 or 3 -- no lane means no "
            "protocols, neither one. Launch via lane1/lane2/lane3; do not set "
            "LANE inline and do not fall back to Lane 1 (harmonic-forge#659).",
            file=sys.stderr,
        )
        return 2
    try:
        repo = resolve_repo(lane, args.repo, Path.cwd())
    except ValueError as exc:
        print(f"belt_plan: {exc}.", file=sys.stderr)
        return 2
    try:
        workspace = workspace_for(Path.cwd())
        calls = canonical_calls(lane, workspace, repo)
        served = plugin_belt(lane, workspace, Path.cwd()) if route_mod_loaded() else None
        # harmonic-forge#1746 (S4): served only while the plugin's supervisor for
        # this very scope is alive in this session, read from its claim.
        if (not args.fallback and served is not None
                and served.get("repo") == repo
                and wait_for_claim(lane, workspace, repo)):
            calls["plugin_monitor"] = PLUGIN_MONITOR_DESCRIPTION
            calls["report"] = (
                f"LANE={lane}: the lane plugin's monitor \"{PLUGIN_MONITOR_DESCRIPTION}\" serves "
                "this belt (its supervisor is live in this session): make no Monitor call, and "
                "report the loop job id. Every re-arm runs belt_plan.py --fallback with the same "
                "arguments. Never ask the operator whether to stop (harmonic-forge#1746).")
    except (ManifestError, KeyError) as exc:
        print(f"belt_plan: {exc}. A belt arms from inside an onboarded checkout or "
              "one of its worktrees, so it can be scoped to that checkout's workspace "
              "(harmonic-forge#917).", file=sys.stderr)
        return 2
    # harmonic-forge#1844: stop this claude process's earlier-conversation watcher
    # of the same scope, which would hold the flock the new Monitor needs. A
    # plugin-served plan reaps too: the plugin watcher takes that same lock, but
    # it is never selected, because the identity is argv[1:] plus a python
    # argv[0] and the plugin watcher's argv lacks the `--deadline-seconds` pair.
    if not REAP_ENABLED:
        calls["reaped"] = []
    else:
        result = reap_stale_watchers(calls["monitor"]["command"])
        calls["reaped"] = result["reaped"]
        if result["survivors"]:
            calls["reap_survivors"] = result["survivors"]
    print(json.dumps(calls, indent=2))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
