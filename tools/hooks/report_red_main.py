#!/usr/bin/env python3
"""SessionStart notice for a red `main` (harmonic-forge#566, follow-up to
#504's own AC6 question — "does a green PR check guarantee a green main
after merge?" -- answered no, and deliberately scoped out of #504).

## Why `main` can go red after a green PR

Two ordinary mechanisms, neither exotic:

1. **The base moves.** A PR's checks run against a merge preview -- head
   merged into base at that moment. Two branches individually green can be
   red together.
2. **A squash merge produces a commit no CI run has ever seen** -- every
   repo here squash-merges with `delete_branch_on_merge: true`, so the
   commit that lands on `main` is not the commit any PR check ran against.

The incident that filed this issue, 2026-09-07:

| Time | Event |
|---|---|
| 22:34 | last green `main` -- `1dd4d8b` |
| 00:12 | Lane 3 Gate Results -- harmonic-forge#494 -- PASS |
| 00:13 | `main` CI on the merge commit `0359854`: **failure** |
| 03:19 | `main` CI on `3be6c75`: **failure**, the same 3 tests |

Three hours, two merges, nobody noticed. #504 covers the 00:12 line (a PASS
may not outrun the PR's own CI). Nothing covered the 00:13 line until this
file -- `main`'s own CI going red with no one watching.

## Scope: notice and report, never gate/revert/auto-fix (AC4)

A merge cannot be blocked on a signal that only exists after it lands. This
module measures and reports; it does not touch `main`, does not revert, and
does not attempt a fix. That boundary is #504's own, held here too.

## Delivery mechanism (AC1): `SessionStart`

Chosen over a standalone daemon/cron because this platform has neither
today, and the deliverable is "reaches the session most likely to be able to
act" -- which IS the next session someone opens, not a notification queued
for nobody. `SessionStart` fires on every `startup`/`resume`/`clear`
(deliberately not `compact`, which is mid-session continuity, not a fresh
look at the world) and is already the established wake-up point for a
comparable cross-cutting notice (`belt_wakeup.py`). The tradeoff, stated
plainly: a red `main` between two session starts is not surfaced until the
next one opens -- acceptable because the alternative (a background poller)
does not exist in this platform yet, and the honest fallback for the gap
between sessions is unchanged from before this issue: the next PR against
that base still gets its own CI signal.

## Reuses `gate_ci.py`'s existing CI-health primitives (AC6)

`ci_conclusion()` and `required_checks()` are the same functions #504's gate
already uses -- no second reading of "is CI green" is written here. This
module is a second, later call site into the same primitives, not a second
implementation of what they compute.

## Which run is read (harmonic-forge#2059)

The newest finished run on `main` of the workflow that produces the required
checks (`gate_ci.newest_main_conclusion`): two calls. Reading the tip instead
costs one call for every run on it (hrse's collects dozens), and says nothing
for a repo whose CI does not run on a push: hrse's runs once a day, so its tip
usually has no `verify` at all. A repo where that workflow does not exist, or
has no finished run on `main` that started in the last 7 days, or whose newest
one did not run the required checks, or skipped them, is read at its tip.

The run may be on an older commit than the tip, and the report names that
commit. So:

- hrse's report waits for its next scheduled run to finish. That is usually
  about a day; GitHub can start one late or skip one, so it can be longer.
- For up to 7 days after a repo deletes that workflow, or moves the check out
  of it, its last run there still answers. After that the tip is read.
- While CI is still running on the tip, the previous finished commit is
  judged. A push is reported at the first session start after its CI finishes.
- A red run that a newer green one follows is not reported.
- A tip whose only result is not on `main` (a release tag's run) is not seen.
- While a run is being re-run it is not finished, so the one before it
  answers, and a red already reported can be reported again.

## Dedup (AC3): one notification per distinct (repo, sha, state)

A state file keyed by repo records the last (sha, state) reported. An
unchanged red stays quiet; a NEW red -- a different sha, or a repo that had
gone green in between -- reports again. Best-effort: a corrupt or unreadable
state file is treated as empty (report once more, worse than silence) rather
than raising into a `SessionStart` hook, where an exception here must never
cost the session its start.

## Fails silent on an unreachable API (AC5)

`ci_conclusion()`'s own `"unknown"` state already covers "could not read
checks" -- this module reports only on `"red"`, so an unreachable GitHub
(which surfaces as `"unknown"`, never `"red"`) produces no report, matching
AC5's "an unavailable GitHub is not a red main" requirement exactly, with no
extra logic needed here to enforce it.

## An unprotected branch does not fall back to "every check is required"
(preclose-inspection finding)

`gate_ci.required_checks()` returns an empty set when a branch has no
protection rule at all (`None` only when the read fails; harmonic-forge#1103) -- true today for 3 of the 4 `REPO_PREFIXES` repos (verified
live: only `vitalharmony/hrse` has one). `gate_ci`'s own docstring calls the
unscoped-scan fallback "the stricter direction," which is correct for a GATE
(refusing a PASS on ambiguous input is safe) and wrong for a REPORTER: an
unscoped scan grades every check on the commit, including ones nobody
intended to gate on. Live-reproduced: `vitalharmony/cymagraph-infra`'s
current `main` tip carries only a failed `Dependabot` run -- unscoped, that
reads as a red `main`; the repo's actual code CI never even ran on that
commit.

So this module never leaves `required` unscoped: `DEFAULT_REQUIRED_CHECKS =
{"verify"}` is used whenever `required_checks()` returns `None` or an empty set. Empirically
the house's one canonical CI job name -- confirmed live present on `main`'s
recent history in `vitalharmony/hrse` (the one repo with real branch
protection, whose contexts list is exactly `["verify"]`) and
`vitalharmony/harmonic-forge`. Where a repo's current tip never ran it at
all (`openclaw-projects` has zero check runs on `main`; a Dependabot-only
commit on `cymagraph-infra` never runs it either), `ci_conclusion()` reports
`absent`, not `red` -- exactly the "not asked yet" distinction its own
docstring insists on, and not a false alarm either way.

## Reds recorded, not overwritten, by a non-terminal reading (preclose-inspection finding)

The dedup state is written for a repo only when this run resolves a
`"red"` or `"green"` reading -- never on `"pending"`/`"absent"`/`"unknown"`.
A transient API hiccup between two session starts (a rate limit, a
re-dispatching workflow mid-run) must not erase the memory that this exact
red was already reported: without this guard, the next `unknown`/`pending`
reading would overwrite the stored `"red"` entry, and the following run
would read the still-red commit as new and report it again -- exactly the
"a still-red main is not news twice" property AC3 names.

## Registered only in harmonic-forge's own checkout -- a disclosed gap, not
a silent one (preclose-inspection finding)

This hook is wired into harmonic-forge's own `.claude/settings.json` only.
A session started in a consuming repo -- HRSE2 above all, where most of
this platform's real work happens -- never runs it today. The same R-0353
propagation gap harmonic-forge#565 named for its own hook applies here:
adding the identical `SessionStart` line to `~/Harmonic_Projects/HRSE2/
.claude/settings.json` (matching `belt_wakeup.py`'s existing
`startup|resume|clear|fork` matcher there) is real follow-up work, not done
by this change -- HRSE2's own lane-protocol forbids editing its tracked
files from outside a Lane 2 worktree/PR, which this issue's Tooling
Exception scope (harmonic-forge only) does not authorize reaching into.

## One caveat, disclosed rather than silently accepted: single-session delivery

Dedup is keyed on `(repo, sha, state)`, not on which session receives the
notice. The first session to start after a new red is the one that sees it;
a second session started moments later reads the same, now-recorded, state
and stays silent. This is a real property of a stateless `SessionStart`
notice, not a bug to be fixed here -- a "mark read per session" design would
need per-session identity this hook has no reason to track otherwise, and
AC1 asks for "the session most likely to be able to act," not every session.
Named here so the tradeoff is a decision, not an unstated assumption.

## Repo list: the same one `batch_auth.py` already maintains

`REPO_PREFIXES` names every repo "under the platform's management" per its
own docstring (credential isolation, not merely a shorthand table) -- reused
here rather than a second, driftable list of the same four repos.

## Parallel read under one deadline, saved per repo (harmonic-forge#2039)

The repos are read in parallel (operator ruling Q39): one future per repo,
each under that repo's own gh slot, so a cross-account repo is never read
with the ambient login, and a slow repo cannot starve the ones after it. All
of them share one deadline, `SWEEP_BUDGET_S` after import, inside the hook's
20 s registration: each `gh` call is capped at what is left of it, and a repo
unfinished at the deadline reads as `unknown` (never recorded, never
`green`). Each red or green reading is saved as it arrives, on the main
thread only, through a temp file and `os.replace`, so a concurrent reader
never sees a truncated file. Accepted window: if the host kills the process
after a new red is saved and before it is printed, that red is not shown
until its SHA changes; the deadline exists to prevent that kill. Two sessions
starting together can duplicate a report (the last `os.replace` wins) but
never lose one.
"""

from __future__ import annotations

import json
import os
import subprocess
import sys
import tempfile
import time
from concurrent.futures import ThreadPoolExecutor, as_completed
from pathlib import Path

from hook_identity import slot_env as _slot_env  # noqa: E402

sys.path.insert(0, str(Path(__file__).resolve().parent))
from batch_auth import REPO_PREFIXES, REPO_PREFIXES_ERROR  # noqa: E402

sys.path.insert(0, str(Path(__file__).resolve().parent.parent / "gh"))
import gate_ci  # noqa: E402

STATE_PATH = Path.home() / ".claude" / "state" / "main-ci-status.json"

#: The 20 s registration (`.claude/settings.json:362`) less start-up, the final save and the print.
SWEEP_BUDGET_S = 15.0
_HOOK_T0 = time.monotonic()

#: Used whenever `gate_ci.required_checks()` returns `None` or an empty set (no branch
#: protection configured) -- see the module docstring's "unprotected branch"
#: section for why an unscoped scan is the wrong fallback for a reporter.
DEFAULT_REQUIRED_CHECKS = set(gate_ci.DEFAULT_REQUIRED_CHECKS)


def _run(cmd: list[str], env: dict[str, str] | None = None,
         timeout: float = 30.0) -> tuple[int, str]:
    try:
        result = subprocess.run(cmd, capture_output=True, text=True, timeout=timeout, env=env)
    except (OSError, subprocess.SubprocessError) as exc:
        return 1, str(exc)
    return result.returncode, result.stdout if result.returncode == 0 else result.stderr


def _run_for(repo: str, deadline: float | None = None):
    """harmonic-forge#804: this sweep spans accounts, so each repo gets its own slot.

    harmonic-forge#2039: with a `deadline` (a `time.monotonic()` value), each
    call is capped at what is left of it, and a call after it runs nothing."""
    env = _slot_env(repo)
    if deadline is None:
        return lambda cmd: _run(cmd, env=env)

    def run(cmd: list[str]) -> tuple[int, str]:
        left = deadline - time.monotonic()
        if left <= 0:
            return 1, "report_red_main: sweep budget spent"
        return _run(cmd, env=env, timeout=min(30.0, left))

    return run


def _main_sha(repo: str, run=None) -> str | None:
    run = run or _run_for(repo)
    code, out = run(["gh", "api", f"repos/{repo}/commits/main", "--jq", ".sha"])
    if code != 0:
        return None
    sha = out.strip()
    return sha or None


def _load_state(path: Path | None = None) -> dict:
    path = path or STATE_PATH
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
        return data if isinstance(data, dict) else {}
    except (OSError, ValueError):
        return {}


def _save_state(state: dict, path: Path | None = None) -> None:
    """Best-effort. A dedup write that fails must not cost the report --
    worse case is re-reporting an already-seen red, never a lost one."""
    path = path or STATE_PATH
    try:
        path.parent.mkdir(parents=True, exist_ok=True)
        fd, tmp = tempfile.mkstemp(dir=path.parent, prefix=path.name + ".")
    except OSError:
        return
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as handle:
            handle.write(json.dumps(state))
        os.replace(tmp, path)
    except OSError:
        Path(tmp).unlink(missing_ok=True)


def check_repo(repo: str, run=None, sha=None) -> tuple[str, str] | None:
    """`(sha, detail)` if this repo's `main` is newly red, else None.

    `sha`/`run` injected for tests -- no test may reach `gh api`. An explicit
    `sha` is the commit judged.
    """
    reading = _reading(repo, run or _run_for(repo), sha)
    if reading is None or reading[1] != "red":
        return None
    return reading[0], reading[2]


def _reading(repo: str, run, sha: str | None = None) -> tuple[str, str, str] | None:
    """`(sha, state, detail)` for this repo's `main`, or None when its tip
    cannot be read. See "Which run is read" in the module docstring."""
    required = gate_ci.required_checks(repo, run=run, at="main") or DEFAULT_REQUIRED_CHECKS
    if sha is None:
        newest = gate_ci.newest_main_conclusion(repo, required, run=run)
        if newest is not None:
            return newest
        sha = _main_sha(repo, run=run)
        if sha is None:
            return None
    return sha, *gate_ci.ci_conclusion(repo, sha, run=run, required=required)


def _read_repo(repo: str, run) -> tuple[str, str, str] | None:
    """`_reading`, or None when it raises. Runs on a worker thread, so it reads
    and writes nothing shared (harmonic-forge#2039)."""
    try:
        return _reading(repo, run)
    except Exception:
        return None


def check_all(repos: dict[str, str] | None = None, run=None,
              state_path: Path | None = None,
              deadline: float | None = None) -> list[dict]:
    """Every repo whose `main` is NEWLY red (AC1/AC3), as a list of
    `{"repo", "sha", "detail"}`. Reads every repo in parallel, each under its
    own slot, until `deadline`, and saves the dedup state file after each
    recorded reading, so a kill mid-sweep does not re-derive the ones already
    read. A repo unfinished at the deadline reads as `unknown`."""
    repos = repos if repos is not None else REPO_PREFIXES
    seen = _load_state(state_path)
    reports: list[dict] = []
    if not repos:
        return reports
    runners = {repo: run or _run_for(repo, deadline) for repo in repos}
    pool = ThreadPoolExecutor(max_workers=len(runners))
    futures = {pool.submit(_read_repo, repo, r): repo for repo, r in runners.items()}
    timeout = None if deadline is None else max(0.0, deadline - time.monotonic())
    try:
        for future in as_completed(futures, timeout=timeout):
            repo = futures[future]
            reading = future.result()
            if reading is None:
                continue
            head, state, detail = reading
            prior = seen.get(repo)
            prior = prior if isinstance(prior, dict) else {}  # a corrupt entry reads as empty
            if state == "red":
                if prior.get("sha") == head and prior.get("state") == "red":
                    continue  # already reported this exact (repo, sha) (AC3)
                reports.append({"repo": repo, "sha": head, "detail": detail})
            # Only a red or green reading is recorded. A transient "pending" /
            # "absent" / "unknown" reading must never overwrite a stored "red" --
            # doing so would erase the memory that this exact commit was already
            # reported, and the next call would read the still-red commit as new
            # (preclose-inspection finding; AC3: "a still-red main is not news
            # twice").
            if state in ("red", "green"):
                seen[repo] = {"sha": head, "state": state}
                _save_state(seen, state_path)
    except TimeoutError:
        pass
    finally:
        pool.shutdown(wait=False, cancel_futures=True)
    order = {repo: i for i, repo in enumerate(repos)}
    reports.sort(key=lambda report: order[report["repo"]])
    return reports


def _format(reports: list[dict]) -> str:
    lines = [
        "[MAIN-CI] `main` is red in the following repo(s) -- notice only, "
        "nothing here gates, reverts, or fixes it (harmonic-forge#566):",
    ]
    for report in reports:
        lines.append(
            f"  - {report['repo']} @ `{report['sha'][:8]}`: {report['detail']}"
        )
    lines.append(
        "This is the FIRST report for each commit above; an unchanged red "
        "will not repeat until it either changes or clears."
    )
    return "\n".join(lines)


def handle(state_path: Path | None = None) -> dict:
    try:
        reports = check_all(state_path=state_path, deadline=_HOOK_T0 + SWEEP_BUDGET_S)
    except Exception:
        # AC5's spirit extended to the whole handler, not just ci_conclusion's
        # own unknown/red split: a SessionStart hook must never fail a
        # session start over a reporting feature.
        return {}
    if not reports and (REPO_PREFIXES or not REPO_PREFIXES_ERROR):
        return {}
    # harmonic-forge#1596: an unreadable manifest maps no repo; say so, never a silent pass.
    text = _format(reports) if reports else (
        f"[MAIN-CI] no repo checked: projects.toml could not be read ({REPO_PREFIXES_ERROR}).")
    return {"hookSpecificOutput": {"hookEventName": "SessionStart", "additionalContext": text}}


def main() -> int:
    try:
        json.load(sys.stdin)  # payload unused; this check is repo-scoped, not session-scoped
    except (json.JSONDecodeError, ValueError):
        pass
    out = handle()
    if out:
        print(json.dumps(out))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
