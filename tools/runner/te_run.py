#!/usr/bin/env python3
"""The te-runner's serial driver (harmonic-forge#1055, G1, G3).

    te_run.py run --queue FILE --max-budget-usd N [--max-steps 5]

Works a `te_queue.py` queue one item at a time. The harness alone writes item
statuses: the agent is never given the queue path. Per item:

1. re-check eligibility (`te_queue.first_failure`); an ineligible item is
   reduced and set aside without a checkout;
2. archive an earlier attempt's local traces (`archive_previous_attempt`,
   harmonic-forge#1195): its clone becomes a patch under
   `TE_RUNNER_HOME/archive/<N>/<k>/`, `refs/te-runner/<N>` moves to
   `refs/te-runner-archive/<N>/<k>` and its local branch is deleted. An open
   runner PR for the issue still blocks it. Then create `fix/<N>-te-runner`
   (attempt 1) or `fix/<N>-te-runner-a<k>` from `origin/main` in a fresh `git
   clone --shared`; a runner-fork branch is never deleted or force-pushed, so
   a name that exists there moves on to the next attempt. The agent and every
   run of its code (the check steps, the kill-check tests) run inside
   `sandbox.py`'s allowlist `bwrap` boundary (harmonic-forge#1098);
3. run `claude -p --max-turns 60` in it (`launch_base`: no discovered
   settings, never `--bare`), under an `AGENT_TIMEOUT_S` wall
   timeout, with `te-runner.settings.json` (its hooks passed explicitly), the
   runner's own key and gh config (`sandbox.runner_env`), and stream-json with
   hook events. G3: the run aborts unless `SessionStart`, `UserPromptSubmit`
   and `Stop` hook events each appear and `init.apiKeySource` is not `none`.
   A wall timeout or `error_max_turns` sets the item aside as `budget`, and
   the run goes on to the next item;
4. the check (`CHECK_STEPS`), `kill_runner.py run`, then `kill_check.py` over checks
   generated from the bundle and the agent's own diff reversed (operator
   ruling on this issue), and `deny_check.py diff`;
5. `verdict.reduce` over the facts: machine checks only, no model verdict
   (harmonic-forge#1195). Only `green` is pushed to the `runner-fork` remote
   and opened as a PR from the runner identity; `pushed_sha` is saved before
   the push. The live PR is then read into the facts and reduced again, and
   its CI is read through `gate_ci.authorizing_conclusion` into
   `verdict.merge_authorization`: pending CI opens the PR but never
   authorizes a merge, and red CI sets the item aside. The runner never
   merges, closes, labels or comments on an issue.

`deny_check.py boundary` runs once at start: a failure aborts the run. Then
`preflight.py`'s checks run (harmonic-forge#1112 AC9); any failure aborts
the run, listing every one. `te_run.py preflight --queue FILE` runs them alone.

No oracle process runs with `PYTHONSAFEPATH` (harmonic-forge#1112 AC2): it kept
the repo off `sys.path`, so no check could import it. A head-authored module
that would shadow pytest or the standard library is a `deny_check.py diff` hit.

The check fact (AC4, reforged after preclose pass 1): the runner runs each
step of `CHECK_STEPS` (mise.toml's `check`, `ci-check` inlined) on its own,
for base and head alike, in a fresh `--shared` clone of the pinned SHA in a
per-process `mkdtemp` directory. Only the test step is base-relative: a test
ID failing on the head and not on the base, a module-level error, a test step
that exits non-zero naming no test, or fewer tests run. Every other step fails
the head on any non-zero exit, and failing on the base is fatal. The base's
result is cached under `BASE_CHECK_ROOT/<sha>/`, under a lock and atomically,
only when the run completed.

Every per-item artifact is kept under `RUNS_ROOT/<run_id>/<issue>/` (AC7); the
newest `KEEP_RUNS` runs are kept, older ones pruned at run start.

Exit 0 when the queue was worked, 3 when the run aborted (boundary, preflight,
G3, or a blocked item), 2 on an error before any item ran.
"""
from __future__ import annotations

import argparse
import collections
import datetime as dt
import fcntl
import json
import math
import os
import re
import secrets
import shutil
import signal
import subprocess
import stat
import sys
import tempfile
import uuid
from pathlib import Path

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE))
sys.path.insert(0, str(HERE.parent / "lane"))
sys.path.insert(0, str(HERE.parent / "telemetry"))
sys.path.insert(0, str(HERE.parent / "gh"))
import acceptance
import deny_check
import gate_ci
import preflight
import provision
import sandbox
import queue_state
import te_queue
import verdict

SOURCE = HERE.parent.parent
provision_clone = provision.provision_clone
SETTINGS = HERE / "te-runner.settings.json"
WORKTREE_ROOT = Path.home() / "Harmonic_Projects" / ".worktrees"
RUNNER_LOGIN = deny_check.RUNNER_LOGIN
FORK_URL = f"https://github.com/{RUNNER_LOGIN}/harmonic-forge.git"
REQUIRED_HOOKS = ("SessionStart", "UserPromptSubmit", "Stop")
SELF_FLAG = "TE-RUNNER-SELF-FLAG:"
#: The agent clone's `origin` (AC3): manifest code reads owner/name from it.
#: Objects are still borrowed from SOURCE through the clone's alternates.
UPSTREAM_URL = "https://github.com/vitalharmony/harmonic-forge.git"
TE_RUNNER_HOME = Path.home() / ".local" / "share" / "te-runner"
RUNS_ROOT = TE_RUNNER_HOME / "runs"
#: Earlier attempts' local traces, one renamed directory per attempt (#1195).
ARCHIVE_ROOT = TE_RUNNER_HOME / "archive"
#: The agent's bounds (harmonic-forge#1195): turns, then wall seconds.
MAX_TURNS = 60
AGENT_TIMEOUT_S = 1200
#: Result subtypes that are the `budget` clause, and the detail each carries.
BUDGET_SUBTYPES = {"error_max_budget_usd": "budget exceeded",
                   "error_max_turns": f"agent hit --max-turns {MAX_TURNS}"}
BASE_CHECK_ROOT = TE_RUNNER_HOME / "base-check"
KEEP_RUNS = 10
CLAUDE = "claude"
#: The runner identity's token, for the agent's gh only: bwrap cannot reach the
#: keyring (harmonic-forge#1107). Mode 0o600, non-empty, or the run aborts.
RUNNER_GH_TOKEN = Path.home() / ".config" / "te-runner" / "gh-token"
#: How much of the agent's stderr a G3 abort carries.
STDERR_TAIL_LINES, STDERR_TAIL_CHARS = 20, 2000
RECONCILED = "recovery (push attempted):"
#: Every `done` item carries these keys (AC3); work_item fills what it learned.
DONE_KEYS = {"reason": "", "verdict": None, "facts": None, "ac_titles": [], "diff_stat": "",
             "head_sha": "", "branch": "", "pr": "", "pushed_sha": "", "merge": None,
             "attempt": 0, "live_read_at": ""}


class Abort(Exception):
    """The whole run stops; the current item is blocked with this note."""


class Blocked(Exception):
    """This item cannot proceed; the note says why."""


class ItemTimeout(Exception):
    """The agent ran past AGENT_TIMEOUT_S and was killed; the item is set aside
    as `budget` and the run goes on."""


def log(step: str, message: str) -> None:
    stamp = dt.datetime.now(dt.timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
    print(f"{stamp} te-run {step}: {message}", file=sys.stderr, flush=True)


def run(argv: list[str], *, cwd: Path | None = None, env: dict[str, str] | None = None,
        timeout: int | None = None) -> subprocess.CompletedProcess:
    try:
        # errors="replace": an agent's non-UTF-8 output must never escape the
        # per-item boundary as UnicodeDecodeError. The reverse patch, whose
        # bytes matter, is read separately (kill_check_checks).
        return subprocess.run(argv, cwd=cwd, env=env, capture_output=True, text=True,
                              errors="replace", timeout=timeout)
    except (OSError, subprocess.TimeoutExpired) as exc:
        return subprocess.CompletedProcess(argv, 127, "", f"{argv[0]}: {exc}")


def git(*args: str, cwd: Path | None = None) -> str:
    # SOURCE is read at call time, never bound as a default: a default would
    # freeze the module's value and ignore any later change to it.
    result = run(["git", *args], cwd=cwd or SOURCE)
    if result.returncode:
        raise Blocked(f"git {' '.join(args)} failed: {result.stderr.strip()[:200]}")
    return result.stdout.strip()


def source_objects() -> Path:
    """SOURCE's object store: the `--shared` clone borrows its objects from
    here, so each boundary that runs git in the clone names it as a read-only
    input (the allowlist hides everything else in SOURCE)."""
    return (SOURCE / git("rev-parse", "--git-path", "objects")).resolve()


def oracle_env(env: dict[str, str]) -> dict[str, str]:
    """No `PYTHONSAFEPATH`, inherited or set (AC2): the oracle's checks must
    import the repo. Shadowing is denied statically (`deny_check.shadows`)."""
    clean = {k: v for k, v in env.items() if k != "PYTHONSAFEPATH"}
    return {**clean, "PYTHONDONTWRITEBYTECODE": "1"}


def keep(evidence: Path | None, name: str, result: subprocess.CompletedProcess) -> None:
    """A subprocess's stdout and stderr, kept beside the item (AC7)."""
    if evidence is None:
        return
    evidence.mkdir(parents=True, exist_ok=True)
    (evidence / f"{name}.stdout").write_text(result.stdout or "", encoding="utf-8")
    (evidence / f"{name}.stderr").write_text(result.stderr or "", encoding="utf-8")


def prune_runs(root: Path, keep_runs: int = KEEP_RUNS) -> None:
    """The newest `keep_runs` run dirs stay; older ones go. Run ids sort by time."""
    if not root.is_dir():
        return
    runs = sorted(p for p in root.iterdir() if p.is_dir() and not p.is_symlink())
    for old in runs[:-keep_runs] if keep_runs > 0 else runs:
        shutil.rmtree(old, ignore_errors=True)


def new_run_id() -> str:
    # A random suffix: two runs in the same second must never share an id.
    return ("run-" + dt.datetime.now(dt.timezone.utc).strftime("%Y%m%dT%H%M%SZ")
            + "-" + secrets.token_hex(4))


# --- the queue -------------------------------------------------------------------

def reconcile(state: dict) -> bool:
    """A kill between push and save leaves `pushed_sha` without `pr`: make the
    pushed branch visible, then `queue_state.recover` blocks the rest."""
    changed = False
    for item in state["items"]:
        if item["status"] in ("blocked", "in_progress") and item.get("pushed_sha") \
                and not item.get("pr"):
            if item["note"].startswith(RECONCILED):
                continue
            # pushed_sha is saved before the push, so it proves an attempt, not
            # a push: say so, and keep what the run itself recorded.
            item["status"] = "blocked"
            item["note"] = (f"{RECONCILED} branch {item.get('branch')} may have been pushed to "
                            f"runner-fork at {item['pushed_sha'][:12]}; no PR was recorded. "
                            f"Earlier note: {item['note'] or 'none'}")
            changed = True
    return queue_state.recover(state) or changed


def save(path: Path, state: dict) -> None:
    queue_state.save(path, state)


# --- the agent run ---------------------------------------------------------------

def agent_prompt(issue: int, body: str, handoff: str) -> str:
    """The issue and its handoff only: never the queue, never a status (AC6)."""
    return (f"Implement harmonic-forge#{issue} in this checkout from the issue and its Lane 1 "
            "handoff below. Commit your work with `git commit` when it is done; do not push, "
            "and do not open a pull request.\n\n"
            "Commands you may run: Read, Edit and Write; in Bash only `git add`, "
            "`git commit`, `git status`, `git diff`, `git log`, `git show`, `git checkout`, "
            "`git switch`, `git restore`, `git stash`, `git mv`, `git rm`, `git reset`, "
            "`git rev-parse`, `git branch`, `python3`, `mise run`, `mise tasks`, `mkdir`, `rm`, "
            "`cp`, `mv` and `touch`. Everything else is refused, `bash`, `sh`, `env`, `eval` "
            "and `xargs` included.\n\n"
            # harmonic-forge#1137: the allow list matches by prefix, so a command that starts
            # with anything else is refused even when every part of it is allowed.
            "Your working directory is already the checkout. Each Bash call is exactly one of "
            "the commands above, starting with it: never prefix `cd` or use `git -C`, never "
            "chain with `&&` or `;`, never pipe (`|`) or redirect (`>`), and never feed "
            "`python3` a heredoc (`<<`) or `-` stdin script. Instead: run multi-line Python as "
            "`python3 -c '...'`, never as a script file (no scratch file anywhere: `.claude/` is "
            "refused and a file outside the checkout is too); run tests in a "
            "subdirectory with `python3 -m unittest discover -s <dir> -t <dir>` or "
            "`python3 -m unittest <dotted.module>`; read full command output rather than "
            "piping it to `head` or `tail`; and inspect files with Read or `python3 -c`, "
            "never `ls`, `cat`, `grep`, `find`, `sed` or `echo`. Some command shapes are refused "
            "even when every part is allowed, and a refused command sets your item aside.\n\n"
            "A refusal is never a reason to stop: use Read or Edit, or an allowed "
            "equivalent, and commit what exists.\n\n"
            "Set environment variables inside `python3` (`os.environ`), never as a command "
            "prefix: `FOO=1 python3 ...` is refused. `pytest` is not installed: run tests with "
            "`python3 -m unittest` or `python3 tools/run_tests.py`.\n\n"
            "The harness runs the kill checks, `mise run check` and the deny check "
            "after you finish. You do not run them and cannot see them: skip any handoff "
            "step that names them (the kill-check bundle, `preclose-check`).\n\n"
            "An acceptance criterion that needs a deployed or live measurement: implement it "
            "and name it in your final message. That alone is not a reason to self-flag.\n\n"
            "If you cannot complete the issue honestly for any other reason, end your final "
            f"message with one line `{SELF_FLAG} <reason>`.\n\n"
            f"## Issue\n\n{body}\n\n## Handoff\n\n{handoff}\n")


def launch_base(settings: Path | None = None) -> list[str]:
    """The one `claude -p` launch mode the agent and the preflight probe share
    (harmonic-forge#1195 rework), so the probe proves enforcement in the mode
    the agent runs in. `--setting-sources ""` loads no user, project or local
    settings file (the clone's discovered `.claude/settings.json` included),
    and `--settings` then supplies te-runner.settings.json alone, hooks and
    all. Never `--bare`: bare mode skips every settings hook, the sentinel's
    included. The mode is passed explicitly, so a change of `claude -p`'s
    default cannot move it."""
    return [CLAUDE, "-p", "--output-format", "stream-json", "--verbose",
            "--include-hook-events", "--setting-sources", "",
            "--settings", str(settings or SETTINGS),
            "--permission-mode", "dontAsk", "--permission-prompts", "none"]


def claude_argv(budget: str, session_id: str | None = None) -> list[str]:
    # harmonic-forge#1188: a known session id, so the run's attribution
    # sidecar line and its usage join on it.
    return (launch_base() + ["--max-budget-usd", budget, "--max-turns", str(MAX_TURNS)]
            + (["--session-id", session_id] if session_id else []))


def record_attrib(session_id: str, issue: int, run_id: object, started: str) -> None:
    """harmonic-forge#1188 AC8: the run's sidecar line, written after the
    agent ran and dated at its start so every call in the run joins to it.
    Never fails the run."""
    try:
        import attrib  # tools/telemetry is on sys.path
        attrib.append(session_id, f"{te_queue.REPO}#{issue}", "te-runner", run_id, "te-run",
                      ts=started)
    except BaseException:
        pass


def parse_stream(text: str) -> dict:
    hooks: collections.Counter = collections.Counter()
    init, result = None, None
    for line in text.splitlines():
        try:
            event = json.loads(line)
        except ValueError:
            continue
        if not isinstance(event, dict):
            continue
        kind, subtype = event.get("type"), event.get("subtype")
        if kind == "system" and subtype in ("hook_started", "hook_response"):
            name = event.get("hook_event") or event.get("hook_name")
            if isinstance(name, str):
                hooks[(subtype, name)] += 1
        elif kind == "system" and subtype == "init":
            init = event
        elif kind == "result":
            result = event
    return {"hooks": hooks, "init": init, "result": result}


def g3_problems(parsed: dict) -> list[str]:
    problems = [f"no {hook} hook events" for hook in REQUIRED_HOOKS
                if not (parsed["hooks"][("hook_started", hook)]
                        and parsed["hooks"][("hook_response", hook)])]
    source = (parsed["init"] or {}).get("apiKeySource")
    if not parsed["init"]:
        problems.append("no init event")
    elif source in (None, "none"):
        problems.append(f"init.apiKeySource is {source!r}: not the runner's own key")
    if not isinstance(parsed["result"], dict):
        problems.append("no result event")
    return problems


def run_agent(clone: Path, prompt: str, budget: str, env: dict[str, str],
              log_path: Path, transcripts: Path, session_id: str | None = None) -> dict:
    if not SETTINGS.is_file():
        raise Abort(f"settings file {SETTINGS} is missing")
    try:
        # The agent runs inside the bwrap boundary (harmonic-forge#1098): only its
        # clone and a private transcripts dir are writable.
        argv = sandbox.wrap(claude_argv(budget, session_id), clone, transcripts, profile="agent",
                            inputs=(source_objects(),))
    except sandbox.SandboxError as exc:
        raise Abort(str(exc)) from exc
    done = _agent_process(argv, clone, env, prompt, log_path)
    log_path.write_text(done.stdout, encoding="utf-8")
    log_path.with_suffix(log_path.suffix + ".stderr").write_text(done.stderr or "",
                                                                 encoding="utf-8")
    parsed = parse_stream(done.stdout)
    problems = g3_problems(parsed)
    if problems:
        message = "G3: " + "; ".join(problems)
        tail = stderr_tail(done.stderr or "")
        if tail:
            message += "; stderr: " + tail
        raise Abort(message)
    if done.returncode:  # G3 passed: the oracle judges the head, the exit is only logged
        tail = stderr_tail(done.stderr or "")
        log("agent", f"claude exited {done.returncode}" + (f"; stderr: {tail}" if tail else ""))
    return parsed


def _agent_process(argv: list[str], clone: Path, env: dict[str, str], prompt: str,
                   log_path: Path) -> subprocess.CompletedProcess:
    """The agent under AGENT_TIMEOUT_S (harmonic-forge#1195). It runs in its own
    session, and a timeout kills the whole process group: `bwrap
    --die-with-parent` ends only bwrap's own child, never the commands the
    agent started, which would outlive the item."""
    try:
        proc = subprocess.Popen(argv, cwd=clone, env=env, stdin=subprocess.PIPE,
                                stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True,
                                errors="replace", start_new_session=True)
    except OSError as exc:
        raise Blocked(f"claude did not start: {exc}") from exc
    try:
        stdout, stderr = proc.communicate(prompt, timeout=AGENT_TIMEOUT_S)
    except subprocess.TimeoutExpired as exc:
        try:
            os.killpg(proc.pid, signal.SIGKILL)
        except ProcessLookupError:
            pass
        stdout, _stderr = proc.communicate()
        log_path.write_text(stdout or "", encoding="utf-8")
        raise ItemTimeout(f"agent wall timeout after {AGENT_TIMEOUT_S}s") from exc
    return subprocess.CompletedProcess(argv, proc.returncode, stdout, stderr)


def stderr_tail(text: str) -> str:
    lines = text.strip().splitlines()[-STDERR_TAIL_LINES:]
    return "\n".join(lines)[-STDERR_TAIL_CHARS:]


def runner_token() -> str | None:
    """The runner token, or None (logged) when it is missing, loose or empty."""
    try:
        mode = stat.S_IMODE(os.stat(RUNNER_GH_TOKEN).st_mode)
        token = RUNNER_GH_TOKEN.read_text(encoding="utf-8").strip()
    except OSError as exc:
        log("token", f"runner gh token {RUNNER_GH_TOKEN} unreadable: {exc}")
        return None
    if mode != 0o600:
        log("token", f"runner gh token {RUNNER_GH_TOKEN} has mode {oct(mode)}, not 0o600")
        return None
    if not token:
        log("token", f"runner gh token {RUNNER_GH_TOKEN} is empty")
        return None
    return token


def probe(agent_env: dict[str, str]) -> bool:
    """HTTPS and identity from inside the agent's boundary, before any item:
    `gh api user` must answer with the runner's login (harmonic-forge#1107)."""
    with tempfile.TemporaryDirectory(prefix="te-run-probe-") as name:
        scratch = Path(name)
        try:
            argv = sandbox.wrap(["gh", "api", "user", "--jq", ".login"], scratch, scratch,
                                profile="agent")
            done = subprocess.run(argv, cwd=scratch, env=agent_env, capture_output=True,
                                  text=True, errors="replace", timeout=120)
        except (sandbox.SandboxError, OSError, subprocess.TimeoutExpired) as exc:
            log("probe", str(exc))
            return False
    login = done.stdout.strip()
    if done.returncode or login != deny_check.RUNNER_LOGIN:
        log("probe", f"exit {done.returncode}, login {login!r}, not {deny_check.RUNNER_LOGIN}; "
                     f"stderr: {stderr_tail(done.stderr or '')}")
        return False
    return True


# --- the oracle --------------------------------------------------------------------

def snapshot_bundle(issue: int, pin: str, scratch: Path) -> Path:
    """`te_queue.snapshot_bundle`, BEFORE the agent runs; a refusal blocks the item."""
    try:
        return te_queue.snapshot_bundle(issue, pin, scratch)
    except te_queue.QueueError as exc:
        raise Blocked(str(exc)) from exc


def kill_facts(issue: int, base: str, head: str, env: dict[str, str], bundle: Path,
               pin: str, evidence: Path | None = None) -> list[dict]:
    result = run([sys.executable, str(HERE / "kill_runner.py"), "run",
                  "--repo", te_queue.REPO, "--issue", str(issue), "--base", base, "--head", head,
                  "--bundle", str(bundle), "--source-repo", str(SOURCE)],
                 cwd=SOURCE, env=oracle_env(env))
    keep(evidence, "kill_runner", result)
    if result.returncode:
        log("kill", f"kill_runner could not run: {result.stderr.strip()[:200]}")
        return []
    try:
        report = json.loads(result.stdout)
        checks, digest = report["checks"], report["bundle_sha256"]
    except (ValueError, KeyError, TypeError):
        return []
    if digest != pin:  # the bundle kill_runner actually ran is the pinned one
        log("kill", "kill_runner ran a bundle other than the pinned one")
        return []
    return checks


def kill_check_checks(bundle: Path, base: str, head: str, scratch: Path) -> Path:
    """One `kill_check.py` check per bundle check: the bundle's files copied
    into the scratch tree, then its test; the stub patch is the agent's change
    reversed, outside the bundle's own paths (operator ruling, harmonic-forge#1055)."""
    owned = set(te_queue.kill_runner.bundle_files(bundle))
    changed = [path for path in git("diff", "--name-only", "--no-renames", "-z", base, head)
               .split("\0") if path and path not in owned]
    patch = scratch / "revert.patch"
    reverse = subprocess.run(["git", "diff", "--binary", "--no-renames", head, base, "--",
                              *changed], cwd=SOURCE, capture_output=True) if changed else None
    if reverse is None or reverse.returncode or not reverse.stdout:
        raise Blocked("the agent's change has nothing to reverse")
    patch.write_bytes(reverse.stdout)
    checks = []
    for entry in te_queue.kill_runner.load_checks(bundle):
        overlay = f"cp -R {_quote(str(bundle / 'files'))}/. . && exec \"$@\""
        # The test executes the agent's code, so it runs inside the oracle
        # boundary, writable = kill_check.py's own scratch tree (the cwd at test
        # time), with the bundle snapshot its one read-only input. The trusted
        # sandbox.py is named by absolute path, never the tree's copy.
        checks.append({"ac": entry["ac"], "mechanism": "the agent's change, reversed",
                       "patch": str(patch),
                       "test": [sys.executable, str(HERE / "sandbox.py"), "here",
                                "--ro", str(bundle), "--",
                                "sh", "-c", overlay, "kill-check", *entry["test"]]})
    path = scratch / "checks.json"
    path.write_text(json.dumps(checks, indent=1), encoding="utf-8")
    return path


def _quote(text: str) -> str:
    return "'" + text.replace("'", "'\\''") + "'"


def kill_receipt(issue: int, base: str, head: str, env: dict[str, str], scratch: Path,
                 bundle: Path) -> bool:
    try:
        checks = kill_check_checks(bundle, base, head, scratch)
    except (Blocked, te_queue.kill_runner.RunnerError) as exc:
        log("kill-check", str(exc))
        return False
    argv = [sys.executable, str(HERE.parent / "gh" / "kill_check.py"), "run",
            "--repo", te_queue.REPO, "--issue", str(issue), "--base", base, "--head", head,
            "--checks", str(checks)]
    # harmonic-forge#1291 (operator ruling 2026-11-19): a session-less caller is
    # the no-session bucket, never a skip, so the runner runs the precheck form
    # first; it writes the receipt the real run's consume() reads.
    validate = run([*argv, "--validate"], cwd=SOURCE, env=oracle_env(env))
    keep(scratch, "kill_check_validate", validate)
    if validate.returncode != 0:
        log("kill-check", "validate: " + (validate.stdout.strip().splitlines() or ["no output"])[-1])
        return False
    result = run(argv, cwd=SOURCE, env=oracle_env(env))
    keep(scratch, "kill_check", result)
    log("kill-check", (result.stdout.strip().splitlines() or ["no output"])[-1])
    return result.returncode == 0


def deny_hits(base: str, head: str) -> list[str]:
    result = run([sys.executable, str(HERE / "deny_check.py"), "diff", "--base", base,
                  "--head", head], cwd=SOURCE)
    if result.returncode not in (0, 3):
        return [f"deny-check could not run: {result.stderr.strip()[:150]}"]
    try:
        return json.loads(result.stdout)["hits"]
    except (ValueError, KeyError, TypeError):
        return ["deny-check printed no result"]



# --- the base-relative check (AC4) --------------------------------------------------
#
# Sticky-wicket REFORGE (harmonic-forge#1112 preclose pass 1): one fail-fast
# `mise run check` never lists every step's result, so the runner owns the
# step list and runs each step on its own. Only the test step is judged
# against the base, by test ID; every other step must pass absolutely.

#: The `check` task's steps, in order, with `ci-check` inlined: the `precheck`
#: dependency first (harmonic-forge#1761), then the run lines, one entry per
#: step, each run on its own (`set -e` and `head` are each step's prelude).
#: `test_te_run.CheckSteps` keeps this equal to mise.toml's run lines.
CHECK_STEPS: tuple[tuple[str, str], ...] = (
    ("effects_validate", 'test ! -f tools/registry/effects.py || python3 tools/registry/effects.py validate || { echo "[PRECHECK] FAILED: effects.py validate; the full check did not run" >&2; exit 1; }'),
    ("check_test_main_last", 'python3 tools/rules/check_test_main_last.py || { echo "[PRECHECK] FAILED: check_test_main_last.py; the full check did not run" >&2; exit 1; }'),
    ("hardcode_scan", 'python3 tools/rules/hardcode_scan.py --check || { echo "[PRECHECK] FAILED: hardcode_scan.py --check; the full check did not run" >&2; exit 1; }'),
    ("check_gh_recognizers", 'python3 tools/rules/check_gh_recognizers.py || { echo "[PRECHECK] FAILED: check_gh_recognizers.py; the full check did not run" >&2; exit 1; }'),
    ("contracts_check", 'test ! -f tools/registry/contracts.py || python3 tools/registry/contracts.py --check || { echo "[PRECHECK] FAILED: contracts.py --check; the full check did not run" >&2; exit 1; }'),
    ("pieces_validate", 'test ! -f tools/registry/pieces.py || python3 tools/registry/pieces.py validate || { echo "[PRECHECK] FAILED: pieces.py validate; the full check did not run" >&2; exit 1; }'),
    ("generate_lists_check", 'test ! -f tools/registry/generate_lists.py || python3 tools/registry/generate_lists.py --check || { echo "[PRECHECK] FAILED: generate_lists.py --check; the full check did not run" >&2; exit 1; }'),
    ("check_protections_offline", 'test ! -f tools/registry/check_protections.py || python3 tools/registry/check_protections.py --offline || { echo "[PRECHECK] FAILED: check_protections.py --offline; the full check did not run" >&2; exit 1; }'),
    ("docs_check", 'test ! -f tools/docs/generate_reference.py || python3 tools/docs/generate_reference.py --check || { echo "[PRECHECK] FAILED: generate_reference.py --check; the full check did not run" >&2; exit 1; }'),
    ("check_doc_refs", 'test ! -f tools/docs/check_doc_refs.py || python3 tools/docs/check_doc_refs.py || { echo "[PRECHECK] FAILED: check_doc_refs.py; the full check did not run" >&2; exit 1; }'),
    ("check_file_size", 'test ! -f tools/rules/check_file_size.py || python3 tools/rules/check_file_size.py || { echo "[PRECHECK] FAILED: check_file_size.py; the full check did not run" >&2; exit 1; }'),
    ("check_imports", 'test ! -f tools/rules/check_imports.py || python3 tools/rules/check_imports.py || { echo "[PRECHECK] FAILED: check_imports.py; the full check did not run" >&2; exit 1; }'),
    ("check_bypasses", 'test ! -f tools/rules/check_bypasses.py || python3 tools/rules/check_bypasses.py || { echo "[PRECHECK] FAILED: check_bypasses.py; the full check did not run" >&2; exit 1; }'),
    ("check_copies", 'test ! -f tools/rules/check_copies.py || python3 tools/rules/check_copies.py || { echo "[PRECHECK] FAILED: check_copies.py; the full check did not run" >&2; exit 1; }'),
    ("move_only", 'test ! -f tools/refactor/move_only.py || python3 tools/refactor/move_only.py || { echo "[PRECHECK] FAILED: move_only.py; the full check did not run" >&2; exit 1; }'),
    ("ruff_check", 'ruff check --no-cache . || { echo "[PRECHECK] FAILED: ruff check --no-cache .; the full check did not run" >&2; exit 1; }'),
    ("precheck_banner", 'echo "[PRECHECK] effects registry and rules scripts clean"'),
    ("py_compile_tools", "find tools -name '*.py' -print0 | xargs -0 -n1 python3 -m py_compile"),
    ("py_compile_sync_rules", "python3 -m py_compile sync_rules.py"),
    ("syntax_banner", 'echo "[CHECK] Syntax-clean: tools/*.py, sync_rules.py"'),
    ("run_tests", "python3 tools/run_tests.py"),
    ("memory_lint_clean",
     "XDG_CONFIG_HOME=/nonexistent/memory-lint-fixture python3 tools/memory/memory_lint.py "
     "--store tools/memory/testdata/clean --gate --today 2026-09-06"),
    ("memory_lint_aging",
     "rc=0; XDG_CONFIG_HOME=/nonexistent/memory-lint-fixture python3 tools/memory/memory_lint.py "
     "--store tools/memory/testdata/aging --gate --today 2026-09-06 >/dev/null || rc=$?\n"
     'test "$rc" -eq 1 || { echo "memory_lint: the aging fixture must FAIL with exit 1 under '
     '--gate (got $rc)"; exit 1; }'),
    ("check_installed_lane_sources",
     'python3 tools/lane/check_installed_lane_sources.py --bin-dir "$HOME/.local/bin" '
     "--skip-if-absent"),
    ("route_floor_mod_tests", "! command -v claude > /dev/null || claude plugin test tools/routing/mod"),
    ("approval_mod_tests", "! command -v claude > /dev/null || claude plugin test tools/approval/mod"),
    ("platform_link_report", "python3 tools/onboard/platform_link_report.py --project ."),
    ("check_cross_registry", "python3 tools/rules/check_cross_registry.py"),
    ("context_budget_ratchet", "python3 tools/memory/context_budget_ratchet.py --repo . --gate"),
    ("check_receipt", 'python3 tools/hooks/check_receipt.py record --repo-root . --head "$head"'),
)
#: The one step judged base-relatively, by test ID.
TEST_STEP = "run_tests"
#: Each step runs under mise's toolchain, never through a mise task.
STEP_PREFIX: tuple[str, ...] = ("mise", "exec", "--")
STEP_PRELUDE = "set -e\nhead=$(git rev-parse HEAD)\n"
#: Fresh per-process check trees live here (`mkdtemp`), never at a fixed path.
CHECK_TREE_ROOT = TE_RUNNER_HOME / "check-trees"

TEST_LINE = re.compile(r"^(?:FAIL|ERROR): (.+?)\s*$", re.M)
RAN_LINE = re.compile(r"^Ran (\d+) tests? in ", re.M)
#: A test ID naming one of these failed outside any one test: a module that
#: did not import, or a class or module fixture (pitch named change B).
MODULE_LEVEL = ("unittest.loader._FailedTest", "_ErrorHolder", "setUpModule", "tearDownModule",
                "setUpClass", "tearDownClass")


def parse_check(text: str) -> dict:
    """The test step's failing test IDs, module-level errors, and tests run
    (`printed_ran`: whether any `Ran N tests` line appeared)."""
    tests = [m.group(1) for m in TEST_LINE.finditer(text)]
    ran = [int(m.group(1)) for m in RAN_LINE.finditer(text)]
    return {"failures": sorted(set(tests)),
            "module_errors": sorted({t for t in tests if any(k in t for k in MODULE_LEVEL)}),
            "ran": sum(ran), "printed_ran": bool(ran)}


def run_steps(tree: Path, env: dict[str, str], evidence: Path | None, name: str) -> dict:
    """Every step in `CHECK_STEPS`, each on its own inside the oracle boundary,
    none short-circuiting another; each step's rc and output kept."""
    steps, step_failures, tests = [], [], None
    for step, script in CHECK_STEPS:
        try:
            argv = sandbox.wrap([*STEP_PREFIX, "sh", "-c", STEP_PRELUDE + script], tree,
                                inputs=(source_objects(),))
        except sandbox.SandboxError as exc:
            raise Abort(str(exc)) from exc
        result = run(argv, cwd=tree, env=oracle_env(env))
        keep(evidence, f"{name}-{step}", result)
        steps.append({"name": step, "rc": result.returncode})
        if step == TEST_STEP:
            tests = {"test_rc": result.returncode,
                     **parse_check(f"{result.stdout}\n{result.stderr}")}
        elif result.returncode:
            step_failures.append(f"{step} exited {result.returncode}")
    tests = tests or {"test_rc": 127, "failures": [], "module_errors": [], "ran": 0,
                      "printed_ran": False}
    # Complete: no step crashed (rc other than 0/1) and the test step said how
    # many tests it ran. Only a complete base run is ever cached.
    complete = all(s["rc"] in (0, 1) for s in steps) and tests["printed_ran"]
    return {"steps": steps, "step_failures": step_failures, "complete": complete, **tests}


def check_sha(sha: str, env: dict[str, str], evidence: Path | None, name: str = "check") -> dict:
    """The check on `sha`, in a fresh `--shared` clone of it in a per-process
    `mkdtemp` directory: the same function for base and head, never the
    agent's working tree (preclose survivors 1 and 6)."""
    CHECK_TREE_ROOT.mkdir(parents=True, exist_ok=True)
    root = Path(tempfile.mkdtemp(prefix=f"{sha[:12]}-", dir=CHECK_TREE_ROOT))
    tree = root / "tree"
    try:
        git("clone", "-q", "--shared", "--no-checkout", str(SOURCE), str(tree))
        git("checkout", "-q", "--detach", sha, cwd=tree)
        git("remote", "set-url", "origin", UPSTREAM_URL, cwd=tree)
        try:
            provision.provision_clone(tree, source_objects())  # harmonic-forge#1127
        except provision.ProvisionError as exc:
            # A step failure, never Abort: the head's is the item's own failure
            # (judge_check), the base's is fatal in preflight, and complete=False
            # keeps it out of the base cache.
            return {"sha": sha, "steps": [], "step_failures": [f"provision_clone: {exc}"],
                    "complete": False, "test_rc": 127, "failures": [],
                    "module_errors": [], "ran": 0, "printed_ran": False}
        return {"sha": sha, **run_steps(tree, env, evidence, name)}
    finally:
        shutil.rmtree(root, ignore_errors=True)


def base_check(base: str, env: dict[str, str]) -> dict:
    """The base's check, once per SHA: under an `fcntl` lock on
    BASE_CHECK_ROOT/<sha>.lock, cached as BASE_CHECK_ROOT/<sha>/result.json
    (written atomically) only when the run completed."""
    BASE_CHECK_ROOT.mkdir(parents=True, exist_ok=True)
    cache = BASE_CHECK_ROOT / base
    stored = cache / "result.json"
    with open(BASE_CHECK_ROOT / f"{base}.lock", "a", encoding="utf-8") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX)
        try:
            data = json.loads(stored.read_text(encoding="utf-8"))
            if isinstance(data, dict) and data.get("sha") == base and data.get("complete"):
                return data
        except (OSError, ValueError):
            pass
        cache.mkdir(parents=True, exist_ok=True)
        data = check_sha(base, env, cache)
        if data["complete"]:
            partial = cache / f".result.{os.getpid()}.tmp"
            partial.write_text(json.dumps(data, indent=1) + "\n", encoding="utf-8")
            os.replace(partial, stored)
        return data


def previous_base(base: str) -> dict | None:
    """The newest cached base other than `base`, for preflight's report."""
    found = []
    for path in BASE_CHECK_ROOT.glob("*/result.json") if BASE_CHECK_ROOT.is_dir() else []:
        if path.parent.name != base:
            try:
                found.append((path.stat().st_mtime, json.loads(path.read_text(encoding="utf-8"))))
            except (OSError, ValueError):
                continue
    return max(found, key=lambda pair: pair[0])[1] if found else None


def judge_check(head: dict, base: dict) -> tuple[int, list[str], list[str]]:
    """(check_rc, new failures, base test failures). Only the test step is
    base-relative; every other step fails the head on any non-zero exit."""
    base_failures = sorted(set(base.get("failures") or []))
    new = sorted(set(head["failures"]) - set(base_failures))
    # Change B: a module-level error on the head always counts as new.
    new += [m for m in head["module_errors"] if m not in new]
    # Change A: a test step that exits non-zero naming no failing test crashed
    # before the tests, never an empty difference.
    if head["test_rc"] and not head["failures"]:
        new.append(f"{TEST_STEP} exited {head['test_rc']} naming no failing test")
    # Sticky-wicket patch 5, the pass-1 reforge's crash rule applied to the
    # head: a test step exiting other than 0 or 1 crashed, whatever it listed.
    if head["test_rc"] not in (0, 1):
        new.append(f"test step exited {head['test_rc']}")
    if head["ran"] < (base.get("ran") or 0):
        new.append(f"head ran {head['ran']} tests, base ran {base.get('ran')}")
    # Every other step is absolute: a failure on the base never masks the head.
    new += [f"step {line}" for line in head.get("step_failures") or []]
    rcs = [s["rc"] for s in head.get("steps") or [] if s["rc"]]
    return (rcs[0] if rcs else 1) if new else 0, new, base_failures


# --- the PR ------------------------------------------------------------------------

def live_facts(pr: str, head: str, env: dict[str, str]) -> dict:
    """The PR's existence and head only: CI is `ci_state`'s (harmonic-forge#1195)."""
    result = run(["gh", "pr", "view", pr, "--repo", te_queue.REPO, "--json", "headRefOid"],
                 env=env)
    try:
        data = json.loads(result.stdout) if not result.returncode else None
    except ValueError:
        data = None
    if not isinstance(data, dict):
        return {"pr_exists": False, "head_sha_matches": False}
    return {"pr_exists": True, "head_sha_matches": data.get("headRefOid") == head}


def ci_state(head: str, env: dict[str, str]) -> tuple[str, str]:
    """The head's CI, through gate_ci's authorizing read and nowhere else (#1195)."""
    def gh(argv: list[str]) -> tuple[int, str]:
        result = run(argv, env=env, timeout=60)
        return result.returncode, result.stdout if not result.returncode else result.stderr
    required = gate_ci.required_checks(te_queue.REPO, run=gh)
    return gate_ci.authorizing_conclusion(te_queue.REPO, head, required or set(), run=gh)


def open_pr(item: dict, state: dict, queue: Path, issue: int, head: str,
            branch: str, titles: list[str], env: dict[str, str]) -> str:
    # Pushed from SOURCE, never from the agent's clone: the clone's .git/config
    # and hooks are agent-writable and would run as the operator (#1098).
    if run(["git", "remote", "get-url", "runner-fork"], cwd=SOURCE).returncode:
        git("remote", "add", "runner-fork", FORK_URL)
    item.update({"pushed_sha": head, "branch": branch})
    save(queue, state)  # before the push: a kill after it stays visible
    pushed = run(["git", "push", "runner-fork", f"{head}:refs/heads/{branch}"], cwd=SOURCE,
                 env=env)
    if pushed.returncode:
        raise Blocked(f"push to runner-fork failed: {pushed.stderr.strip()[:200]}")
    body = (f"Unattended te-runner implementation for harmonic-forge#{issue}.\n\n"
            + "".join(f"- {title}\n" for title in titles)
            + "\nProposed for the operator's review; the runner never merges.\n")
    created = run(["gh", "pr", "create", "--repo", te_queue.REPO, "--base", "main",
                   "--head", f"{RUNNER_LOGIN}:{branch}",
                   "--title", f"te-runner: {titles[0] if titles else 'implementation'} "
                              f"(harmonic-forge#{issue})", "--body", body], env=env)
    url = created.stdout.strip().splitlines()[-1] if created.stdout.strip() else ""
    if created.returncode or not url.startswith("https://"):
        raise Blocked(f"pushed branch {branch} at {head[:12]}, but gh pr create failed: "
                      f"{created.stderr.strip()[:150]}")
    return url


# --- one item ----------------------------------------------------------------------

def ac_titles(body: str) -> list[str]:
    """One short title per criterion, read through the shared matcher (AC11)."""
    return [re.split(r"(?<=[.:])\s", item, maxsplit=1)[0][:80]
            for item in acceptance.items(acceptance.section(body))]


def self_flag(result: dict | None) -> str:
    text = (result or {}).get("result") or ""
    flags = [line.split(SELF_FLAG, 1)[1].strip() for line in str(text).splitlines()
             if SELF_FLAG in line]
    return flags[-1] if flags else ""


def emit_event(issue: int, head: str, extra: dict, cost: object) -> None:
    import emit  # telemetry is best-effort and imported late
    try:
        emit.emit([{"ts": dt.datetime.now(dt.timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ"),
                    "source": "te-runner", "repo": te_queue.REPO, "issue": issue,
                    "sha": head or None, "account": "vitalharmony", "org": "vitalharmony",
                    "actor": "unset", "event_type": "te-runner.item", "subject_kind": "te-issue",
                    "subject_id": f"{te_queue.REPO}#{issue}@{(head or 'none')[:12]}",
                    "provenance": "manual",
                    "attrs": {"reason": extra.get("reason") or "green",
                              "state": (extra.get("verdict") or {}).get("state", "blocked"),
                              "total_cost_usd": cost if isinstance(cost, (int, float)) else -1,
                              "permission_denials": (extra.get("facts") or {}).get(
                                  "permission_denials", -1)}}])
    except Exception as exc:
        log("telemetry", f"not written: {exc}")


# --- the per-item guards (harmonic-forge#1112 sticky-wicket patch 4) ---------------
#
# Every guard work_item checks before it spends, as one list: work_item calls
# `item_preconditions` first and the preflight (`preflight.item_failures`) calls
# the same function per queued item, so a guard added here is a preflight
# failure with no change to the preflight. Each guard raises Blocked.

def attempt_branch(issue: int, attempt: int) -> str:
    """Attempt 1 keeps the original name; later ones are suffixed (#1195)."""
    return f"fix/{issue}-te-runner" + ("" if attempt == 1 else f"-a{attempt}")


def _runner_pr(issue: int, entry: object) -> bool:
    if not isinstance(entry, dict):
        return False
    name = str(entry.get("headRefName") or "")
    return (str(entry.get("title") or "").endswith(f"(harmonic-forge#{issue})")
            or re.fullmatch(rf"fix/{issue}-te-runner(-a\d+)?", name) is not None)


def open_runner_prs(issue: int, env: dict[str, str] | None, source: Path) -> list[dict]:
    """The runner identity's open PRs for this issue; Blocked when unreadable."""
    listed = run(["gh", "pr", "list", "--repo", te_queue.REPO, "--author", RUNNER_LOGIN,
                  "--state", "open", "--search", f"{issue} in:title",
                  "--json", "number,title,headRefName"], cwd=source, env=env, timeout=60)
    try:
        prs = json.loads(listed.stdout) if not listed.returncode else None
    except ValueError:
        prs = None
    if not isinstance(prs, list):
        raise Blocked(f"cannot list the runner's open PRs: {listed.stderr.strip()[:150]}")
    return [p for p in prs if _runner_pr(issue, p)]


def _guard_open_pr(issue: int, env: dict[str, str] | None, source: Path) -> None:
    # An open runner PR is work under review: a new attempt never competes with it.
    open_prs = open_runner_prs(issue, env, source)
    if open_prs:
        raise Blocked(f"runner PR #{open_prs[0].get('number')} for harmonic-forge#{issue} "
                      "is open; no new attempt")


def _fork_has(branch: str, env: dict[str, str] | None, source: Path) -> bool:
    remote = run(["git", "ls-remote", "--heads", FORK_URL, f"refs/heads/{branch}"],
                 cwd=source, env=env, timeout=60)
    if remote.returncode:
        raise Blocked(f"cannot read the runner fork for {branch}: {remote.stderr.strip()[:150]}")
    return bool(remote.stdout.strip())


def _guard_fork_branch(issue: int, env: dict[str, str] | None, source: Path) -> None:
    # Read-only: the fork must be readable to choose the attempt's branch name.
    _fork_has(attempt_branch(issue, 1), env, source)


# --- archive-and-new-attempt (harmonic-forge#1195) ---------------------------------
#
# An earlier attempt's LOCAL traces (its clone, `refs/te-runner/<N>`, a local
# `fix/<N>-te-runner*` branch) are archived, never reused. Crash rule: the
# attempt's directory is written as `.tmp-<k>-<pid>` and renamed into
# `archive/<N>/<k>/` LAST, and only renamed (all-digit) directories count, so
# a half-written archive never advances the attempt number.

def archived_attempts(issue: int) -> int:
    root = ARCHIVE_ROOT / str(issue)
    if not root.is_dir():
        return 0
    return sum(1 for d in root.iterdir() if d.is_dir() and d.name.isdigit())


def _ref_sha(ref: str, source: Path) -> str:
    found = run(["git", "rev-parse", "--verify", "--quiet", f"{ref}^{{commit}}"], cwd=source)
    return found.stdout.strip() if not found.returncode else ""


def _local_branches(issue: int, source: Path) -> list[str]:
    listed = run(["git", "for-each-ref", "--format=%(refname)",
                  f"refs/heads/fix/{issue}-te-runner", f"refs/heads/fix/{issue}-te-runner-a*"],
                 cwd=source)
    if listed.returncode:
        raise Blocked(f"cannot list local branches: {listed.stderr.strip()[:150]}")
    return [line for line in listed.stdout.split() if line]


def _clone_git(clone: Path, *args: str) -> subprocess.CompletedProcess:
    """git in the agent's clone, inside the boundary: its .git/config is
    agent-writable and must never run as the operator (#1098)."""
    try:
        argv = sandbox.wrap(["git", "-C", str(clone), "--no-pager", *args], clone,
                            inputs=(source_objects(),))
    except sandbox.SandboxError as exc:
        raise Blocked(f"cannot archive {clone}: {exc}") from exc
    try:
        return subprocess.run(argv, cwd=clone, capture_output=True, timeout=300)
    except (OSError, subprocess.TimeoutExpired) as exc:
        raise Blocked(f"cannot archive {clone}: git {args[0]}: {exc}") from exc


def _archive_clone(clone: Path, tmp: Path) -> None:
    """The clone's committed and uncommitted work as patches, refusing when the
    clone has work and the patches came out empty (the reset script's rule)."""
    results = {name: _clone_git(clone, *args) for name, args in (
        ("commits", ("log", "-p", "--binary", "--format=fuller", "HEAD", "--not", "--remotes")),
        ("uncommitted", ("diff", "--binary", "--no-ext-diff", "--no-textconv", "HEAD")),
        ("status", ("status", "--porcelain", "--untracked-files=all")),
        ("count", ("rev-list", "--count", "HEAD", "--not", "--remotes")))}
    failed = [f"{name}: {r.stderr.decode('utf-8', 'replace').strip()[:100]}"
              for name, r in results.items() if r.returncode]
    if failed:
        raise Blocked(f"cannot archive {clone}: {'; '.join(failed)}")
    (tmp / "commits.patch").write_bytes(results["commits"].stdout)
    (tmp / "uncommitted.patch").write_bytes(results["uncommitted"].stdout)
    (tmp / "status.txt").write_bytes(results["status"].stdout)
    has_work = (results["status"].stdout.strip()
                or int(results["count"].stdout.decode().strip() or "0") > 0)
    if has_work and not (results["commits"].stdout.strip() or results["uncommitted"].stdout.strip()):
        raise Blocked(f"{clone} has work but its archive came out empty; not removed")


def _finish_stale(issue: int, k: int) -> None:
    """A crash left `.tmp-*` dirs. With no live trace left, the newest one for
    attempt k holds what was archived before the crash: rename it into place."""
    root = ARCHIVE_ROOT / str(issue)
    stale = sorted(root.glob(f".tmp-{k}-*"), key=lambda d: d.stat().st_mtime)
    if stale and not (root / str(k)).exists():
        os.rename(stale.pop(), root / str(k))
    for leftover in root.glob(".tmp-*"):
        shutil.rmtree(leftover, ignore_errors=True)


def archive_previous_attempt(issue: int, env: dict[str, str] | None,
                             source: Path | None = None) -> tuple[int, str]:
    """Archive the last attempt's local traces and return the new attempt's
    `(number, branch)`. The runner fork is only read, never written."""
    source = Path(source or SOURCE)
    root = ARCHIVE_ROOT / str(issue)
    root.mkdir(parents=True, exist_ok=True)
    clone = WORKTREE_ROOT / f"harmonic-forge-{issue}r-impl"
    live_ref = f"refs/te-runner/{issue}"
    k = archived_attempts(issue) + 1  # the attempt whose traces these are
    head = _ref_sha(live_ref, source)
    branches = _local_branches(issue, source)
    if not (clone.exists() or head or branches):
        _finish_stale(issue, k)
    else:
        # Live traces remain, so any `.tmp-*` is incomplete: redo it from them.
        for stale in root.glob(".tmp-*"):
            shutil.rmtree(stale, ignore_errors=True)
        tmp = root / f".tmp-{k}-{os.getpid()}"
        tmp.mkdir()
        if clone.exists():
            _archive_clone(clone, tmp)
        shas = {b: _ref_sha(b, source) for b in branches}
        pinned = head or next((sha for sha in shas.values() if sha), "")
        (tmp / "traces.json").write_text(json.dumps(
            {"attempt": k, "ref": head, "branches": shas, "clone": str(clone)}, indent=1) + "\n",
            encoding="utf-8")
        if pinned:
            git("update-ref", f"refs/te-runner-archive/{issue}/{k}", pinned, cwd=source)
        if head:
            git("update-ref", "-d", live_ref, cwd=source)
        for branch in branches:  # after the ref is archived
            git("update-ref", "-d", branch, cwd=source)
        if clone.exists():
            shutil.rmtree(clone)
        os.rename(tmp, root / str(k))  # last: the archive counts only once complete
        log("archive", f"harmonic-forge#{issue} attempt {k} archived under {root / str(k)}")
    attempt = archived_attempts(issue) + 1
    while _fork_has(attempt_branch(issue, attempt), env, source):
        attempt += 1  # a fork branch is never deleted or force-pushed
    return attempt, attempt_branch(issue, attempt)


def _guard_bundle_pin(issue: int, env: dict[str, str] | None, source: Path) -> None:
    if not te_queue.DIGEST_RE.search(te_queue.handoff(issue) or ""):
        raise Blocked("the handoff pins no kill-bundle-sha256")


def _guard_origin_fetch(issue: int, env: dict[str, str] | None, source: Path) -> None:
    # work_item bases the item on a fresh origin/main; a fetch that cannot run
    # is a refusal before spend, never a mid-item stop (post-verdict gap 3).
    fetched = run(["git", "fetch", "-q", "origin", "main"], cwd=source, env=env)
    if fetched.returncode:
        raise sandbox.RunnerEnvError(
            f"git fetch origin main failed: {fetched.stderr.strip()[:200]}")


ITEM_GUARDS = (_guard_open_pr, _guard_fork_branch, _guard_bundle_pin, _guard_origin_fetch)


def item_preconditions(issue: int, env: dict[str, str] | None = None,
                       source: Path | None = None) -> list[str]:
    """Every guard in ITEM_GUARDS, each refusal collected, never only the first."""
    problems = []
    for guard in ITEM_GUARDS:
        try:
            guard(issue, env, Path(source or SOURCE))
        except (Blocked, sandbox.RunnerEnvError, te_queue.QueueError) as exc:
            # QueueError: _guard_bundle_pin reads the handoff (cross-family
            # finding 2); one guard's refusal never hides another's.
            problems.append(str(exc))
    return problems


def work_item(item: dict, state: dict, queue: Path, budget: str, env: dict[str, str],
              agent_env: dict[str, str], run_dir: Path) -> dict:
    issue = te_queue.issue_number(item["id"])
    failure = te_queue.first_failure(issue)
    body = te_queue.gh_json(f"repos/{te_queue.REPO}/issues/{issue}").get("body") or ""
    titles = ac_titles(body)
    if failure:
        facts = {"eligible": failure[0] != "ineligible",
                 "deny_hits": [failure[1]] if failure[0] == "deny-path" else []}
        return {"facts": facts, "verdict": verdict.reduce(facts), "ac_titles": titles}
    problems = item_preconditions(issue, env)
    if problems:
        raise Blocked("; ".join(problems))
    attempt, branch = archive_previous_attempt(issue, env)
    clone = WORKTREE_ROOT / f"harmonic-forge-{issue}r-impl"
    git("fetch", "-q", "origin", "main")
    base = git("rev-parse", "origin/main")
    # A standalone clone, not a linked worktree: its .git lives inside the
    # boundary's one writable directory, so the agent can commit (#1098).
    git("clone", "-q", "--shared", "--no-checkout", str(SOURCE), str(clone))
    git("checkout", "-q", "-b", branch, base, cwd=clone)
    git("remote", "set-url", "origin", UPSTREAM_URL, cwd=clone)  # AC3
    try:
        provision.provision_clone(clone, source_objects())  # harmonic-forge#1127
    except provision.ProvisionError as exc:
        # The fixed clone path Blocks every later run while it exists, and no
        # agent work exists yet.
        shutil.rmtree(clone, ignore_errors=True)
        raise Blocked(f"cannot provision {clone}: {exc}") from exc
    log("clone", f"{clone} on {branch} (attempt {attempt}) from {base[:12]}")
    # Kept after the item (AC7): never a temporary directory.
    scratch = run_dir / str(issue)
    scratch.mkdir(parents=True, exist_ok=True)
    handoff = te_queue.handoff(issue) or ""
    pinned = te_queue.DIGEST_RE.search(handoff)
    if not pinned:  # item_preconditions checked it; the handoff changed since
        raise Blocked("the handoff pins no kill-bundle-sha256")
    pin = pinned.group(1)
    bundle = snapshot_bundle(issue, pin, scratch)  # before the agent can touch it
    session_id = str(uuid.uuid4())
    started = dt.datetime.now(dt.timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
    # Reforge pass 1: written before the agent runs, so a harvest during the
    # run already finds it.
    record_attrib(session_id, issue, state.get("run_id"), started)
    try:
        parsed = run_agent(clone, agent_prompt(issue, body, handoff),
                           budget, agent_env, scratch / "stream.jsonl", scratch / "transcripts",
                           session_id=session_id)
    except ItemTimeout as exc:
        # Set aside as `budget`; the queue moves on. The head is still pinned so
        # the next attempt archives this one's work.
        git("fetch", "-q", str(clone), "HEAD")
        head = git("rev-parse", "FETCH_HEAD")
        git("update-ref", f"refs/te-runner/{issue}", head)
        log("agent", str(exc))
        facts = {"eligible": True, "deny_hits": [], "permission_denials": 0,
                 "budget_exceeded": True, "budget_detail": "agent wall timeout"}
        return {"head_sha": head, "branch": branch, "attempt": attempt, "ac_titles": titles,
                "facts": facts, "verdict": verdict.reduce(facts)}
    result = parsed["result"]
    # The head is read through SOURCE, never the clone's own git, and pinned
    # by a ref so a gc in SOURCE cannot prune it before the push (#1098).
    git("fetch", "-q", str(clone), "HEAD")
    head = git("rev-parse", "FETCH_HEAD")
    git("update-ref", f"refs/te-runner/{issue}", head)
    log("agent", f"head {head[:12]}, cost {result.get('total_cost_usd')}")
    # A fresh clone of the pinned head, never the agent's tree (survivor 6).
    head_check = check_sha(head, env, scratch)
    base_result = base_check(base, env)
    problems = preflight.base_problems(base_result)
    if base_result.get("step_failures"):  # a non-test step failing on the base is fatal
        raise Abort("; ".join(problems))
    check_rc, new_failures, base_failures = judge_check(head_check, base_result)
    log("check", f"{len(new_failures)} new failure(s), {len(base_failures)} test failure(s) "
                 "on the base")
    kill = kill_facts(issue, base, head, env, bundle, pin, scratch)
    # harmonic-forge#1147 AC6: a failed receipt keeps the facts it judged, so
    # the report names each check; the reducer reads the receipt on its own.
    receipt_ok = bool(kill) and kill_receipt(issue, base, head, env, scratch, bundle)
    log("kill", f"{len(kill)} check(s), receipt {'ok' if receipt_ok else 'failed'}")
    hits = deny_hits(base, head)
    log("deny", f"{len(hits)} hit(s)")
    facts = {"eligible": True, "deny_hits": hits,
             "permission_denials": len(result.get("permission_denials") or []),
             "budget_exceeded": result.get("subtype") in BUDGET_SUBTYPES,
             "budget_detail": BUDGET_SUBTYPES.get(result.get("subtype"), ""),
             "self_flag": self_flag(result), "check_rc": check_rc,
             "check_new_failures": new_failures, "check_base_failures": base_failures,
             "kill": kill, "kill_receipt": receipt_ok,
             # Every clause but the PR's: a branch is pushed only on green.
             "live": {"pr_exists": True, "head_sha_matches": True}}
    outcome = verdict.reduce(facts)
    extra = {"head_sha": head, "branch": branch, "attempt": attempt,
             "diff_stat": (git("diff", "--stat", base, head).splitlines() or [""])[-1].strip(),
             "ac_titles": titles, "total_cost_usd": result.get("total_cost_usd")}
    if outcome["state"] == "green":
        pr = open_pr(item, state, queue, issue, head, branch, titles, env)
        extra["pr"] = pr
        facts["live"] = live_facts(pr, head, env)
        extra["live_read_at"] = dt.datetime.now(dt.timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
        outcome = verdict.reduce(facts)
        # Opening the PR never waited on CI; merging does (harmonic-forge#1195).
        merge = verdict.merge_authorization(*ci_state(head, env))
        extra["merge"] = merge
        log("merge", f"{'authorized' if merge['authorized'] else 'not authorized'} "
                     f"({merge['ci']}: {merge['detail']})")
        outcome = verdict.with_merge(outcome, merge)
    return {**extra, "facts": facts, "verdict": outcome}


def run_queue(queue: Path, budget: str, max_steps: int) -> int:
    with te_queue.queue_lock(queue):
        return _run_queue(queue, budget, max_steps)


def set_status(item: dict, status: str, run_id: str, **fields: object) -> None:
    """Every status change goes through here, so every item this run touches
    carries the run's id and the report can scope to it (harmonic-forge#1056
    sticky-wicket PATCH: stamping by hand at each write site missed some)."""
    item.update({**fields, "status": status, "run_id": run_id})


def _run_queue(queue: Path, budget: str, max_steps: int) -> int:
    state = queue_state.load(queue)
    # The run's id first, saved at once: a run that ends before any item (a
    # boundary failure, an empty queue) must still replace the last run's id,
    # or the report would re-propose that run's work.
    run_id = new_run_id()
    state["run_id"] = run_id
    # The unit's invocation beside the run id: ExecStopPost's report checks it,
    # so a later run that ends before this point never re-reports this one
    # (harmonic-forge#1112 sticky-wicket patch 2).
    state["invocation_id"] = os.environ.get("INVOCATION_ID", "")
    before = {item["id"]: (item["status"], item["note"]) for item in state["items"]}
    reconcile(state)  # queue_state.recover is imported unmodified, so its changes are
    for item in state["items"]:  # detected and stamped here rather than inside it
        if (item["status"], item["note"]) != before[item["id"]]:
            set_status(item, item["status"], run_id)
    save(queue, state)
    run_dir = RUNS_ROOT / run_id
    run_dir.mkdir(parents=True, exist_ok=True)
    prune_runs(RUNS_ROOT)
    problems = deny_check.boundary()
    if problems:
        log("boundary", "; ".join(problems))
        return 3
    env = sandbox.runner_env()
    token = runner_token()
    if token is None:
        return 3
    # Only the agent (and the probe) holds the runner token; the shared env
    # feeds the oracle, kill checks and the PR, and stays token-free.
    agent_env = {**env, "GH_TOKEN": token}
    if not probe(agent_env):
        return 3
    if run_preflight(state, run_dir, env, agent_env)["failures"]:
        return 3
    blocked = False
    # harmonic-forge#1147 AC2a: an unchanged item is passed over before
    # work_item, whose first_failure path would rewrite its reason.
    # The item stays `pending`, so a later fix re-arms it with no queue edit.
    passed_over = set()
    for pending in [i for i in state["items"] if i.get("status") == "pending"]:
        try:
            skipped = te_queue.unchanged(pending)
        except te_queue.QueueError as exc:  # undecidable: pass over this item only
            skipped = f"undecidable ({exc}); passed over this run"
        if skipped:
            passed_over.add(pending["id"])
            log("item", f"{pending['id']} {skipped}")
    worked = 0  # a passed-over item uses no step; each one joins passed_over
    while worked < max_steps:
        item = next((i for i in state["items"]
                     if i.get("status") == "pending" and i["id"] not in passed_over), None)
        if item is None:
            break
        # The dependencies this run works against, read before it starts
        # (sticky-wicket PATCH): a failed read passes the item over, pending.
        try:
            snapshot = te_queue.outcome_record(te_queue.issue_number(item["id"]), run_id, None)
        except te_queue.QueueError as exc:
            passed_over.add(item["id"])
            log("item", f"{item['id']} undecidable ({exc}); passed over this run")
            continue
        set_status(item, "in_progress", run_id)
        worked += 1
        save(queue, state)
        log("item", f"{item['id']} in progress")
        try:
            extra = work_item(item, state, queue, budget, env, agent_env, run_dir)
        except Exception as exc:  # nothing may leave an item in_progress
            set_status(item, "blocked", run_id, note=str(exc))
            save(queue, state)
            emit_event(te_queue.issue_number(item["id"]), item.get("head_sha", ""),
                       {"reason": "blocked"}, None)
            log("item", f"{item['id']} blocked: {exc}")
            if not isinstance(exc, Blocked):  # Abort, or anything unexpected: stop the run
                return 3
            blocked = True
            continue
        outcome = extra["verdict"]
        set_status(item, "done", run_id, **extra, reason=outcome.get("reason") or "",
                   note=outcome.get("detail", ""))
        if outcome.get("reason"):  # AC1: what this set-aside depended on
            item["last_outcome"] = {**snapshot, "reason": outcome["reason"]}
        else:  # green: a stale set-aside record must not gate it later
            item.pop("last_outcome", None)
        for key, default in DONE_KEYS.items():  # never overwrites pushed_sha set before a push
            item.setdefault(key, default)
        save(queue, state)
        emit_event(te_queue.issue_number(item["id"]), extra.get("head_sha", ""), item,
                   extra.get("total_cost_usd"))
        log("item", f"{item['id']} done: {outcome['state']} {outcome.get('reason') or ''}")
    return 3 if blocked else 0


def run_preflight(state: dict, run_dir: Path, env: dict[str, str],
                  agent_env: dict[str, str]) -> dict:
    """AC9's checks and AC12's per-item preconditions; every one runs and every
    failure is logged."""
    scratch = run_dir / "preflight"
    shutil.rmtree(scratch, ignore_errors=True)
    scratch.mkdir(parents=True)
    # A failed fetch is one refusal among the others, never an abort before
    # every check has run and reported (cross-family finding 1).
    fetched = run(["git", "fetch", "-q", "origin", "main"], cwd=SOURCE)
    fetch_problems = ([f"git fetch origin main failed: {fetched.stderr.strip()[:200]}"]
                      if fetched.returncode else [])
    resolved = run(["git", "rev-parse", "--verify", "origin/main^{commit}"], cwd=SOURCE)
    base = "" if resolved.returncode else resolved.stdout.strip()
    issues = preflight.pending_issues(state)

    def permissions() -> list[str]:
        clone = scratch / "probe-clone"
        git("clone", "-q", "--shared", "--no-checkout", str(SOURCE), str(clone))
        git("checkout", "-q", "--detach", base, cwd=clone)
        git("remote", "set-url", "origin", UPSTREAM_URL, cwd=clone)
        provision.provision_clone(clone, source_objects())  # harmonic-forge#1127
        commands = preflight.verification_commands(issues) + list(preflight.PROBE_COMMANDS)
        return preflight.permission_probe(commands, clone, scratch / "probe-transcripts",
                                          agent_env, SETTINGS, (source_objects(),))

    current: dict = {}

    def base_run() -> list[str]:
        current.update(base_check(base, env))
        return preflight.base_problems(current)

    record = preflight.run_all(
        [("origin-fetch", lambda: fetch_problems),
         ("permission-probe", permissions), ("base-check", base_run),
         ("kill-baselines", lambda: preflight.kill_baselines(issues, SOURCE, base, scratch)),
         ("codex", lambda: preflight.codex_parity(scratch, env)),
         ("per-item", lambda: [line for issue in issues for line in preflight.item_failures(
             issue, SOURCE, base, scratch / f"item-{issue}", env)])],
        [("base-regression", lambda: preflight.base_regression(current, previous_base(base)))],
        run_dir)
    for line in record["reported"]:
        log("preflight", f"reported: {line}")
    for line in record["failures"]:
        log("preflight", line)
    return record


def preflight_only(queue: Path) -> int:
    state = queue_state.load(queue)
    run_dir = RUNS_ROOT / new_run_id()
    run_dir.mkdir(parents=True, exist_ok=True)
    prune_runs(RUNS_ROOT)
    env = sandbox.runner_env()
    token = runner_token()
    if token is None:
        return 3
    record = run_preflight(state, run_dir, env, {**env, "GH_TOKEN": token})
    print(run_dir / "preflight.json")
    return 3 if record["failures"] else 0


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    sub = parser.add_subparsers(dest="command", required=True)
    worked = sub.add_parser("run")
    worked.add_argument("--queue", required=True)
    worked.add_argument("--max-budget-usd", required=True)
    worked.add_argument("--max-steps", type=int, default=5)
    sub.add_parser("preflight").add_argument("--queue", required=True)
    args = parser.parse_args(argv)
    try:
        if args.command == "preflight":
            return preflight_only(Path(args.queue))
        if not (math.isfinite(float(args.max_budget_usd)) and float(args.max_budget_usd) > 0) \
                or args.max_steps <= 0:
            raise ValueError("--max-budget-usd must be a finite positive number and "
                             "--max-steps positive")
        return run_queue(Path(args.queue), args.max_budget_usd, args.max_steps)
    except (ValueError, OSError, te_queue.QueueError, sandbox.RunnerEnvError,
            deny_check.DenyError) as exc:
        log("error", str(exc))
        return 2


if __name__ == "__main__":
    sys.exit(main())
