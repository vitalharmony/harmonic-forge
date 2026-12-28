#!/usr/bin/env python3
"""Bring a repo under the 3-lane protocol, idempotently (harmonic-forge#498).

Onboarding used to be a hand procedure spread across five places, each keeping
its own copy of the same facts: `3-lane-protocol.md` § Per-Lane Working
Directories, `sync_rules.py --project`, a copied `.claude/settings.json` hooks
block, a prefix letter in `rules/lane-shorthand.md`, a board mapping in
`gh_issue.py`, and an `autoMemoryDirectory` setting. Since harmonic-forge#1307
the lane hooks are not copied: they come from the Forge lane hook set
(`tools/lane/lane_hooks.json`), which every Claude lane launch passes, and a
project's own settings file holds its project-specific hooks plus the ones that
must also guard a non-lane session. Four repos are covered
today and two more are coming, and every one of those steps could be half-done
without anything noticing.

**Verify is the default; `--apply` writes.** A tool whose default action
mutates six things across a repo is one nobody runs speculatively, and the
whole value here is being able to ask "is this repo actually set up?" cheaply
and often. `mise run hygiene` runs the verify mode across the manifest.

**Exit codes are three-valued on purpose.** 0 = every check passed, 1 = a check
failed, 2 = the run could not happen (bad manifest, missing project). A tool
that returned non-zero for both "found a problem" and "could not look" makes a
CI gate unable to tell a real finding from its own misconfiguration --
`memory_lint`'s missing-store case is the local precedent.

**What this does NOT do yet.** The hooks half reports drift against the Forge
lane hook set plus the project's own hooks; it does not reconcile. That waits on harmonic-forge#324's declarative
agent-surface synchronizer, and pretending otherwise here would mean writing a
second, competing reconciler that #324 then has to delete.
"""
from __future__ import annotations

import argparse
import codecs
import contextlib
import errno
import functools
import io
import json
import os
import re
import stat
import subprocess
import sys
import time
import tomllib
import uuid
from dataclasses import dataclass
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
# The per-user instance settings (harmonic-forge#1505); appended, so nothing
# there shadows a module of this directory.
sys.path.append(str(Path(__file__).resolve().parents[1] / "settings"))

import forge_onboard_gh_shim  # noqa: E402
import forge_onboard_identity  # noqa: E402
import forge_onboard_skills  # noqa: E402
import instance  # noqa: E402
import lane_tasks  # noqa: E402
from required_hooks import REQUIRED_HOOKS, required_hook_gaps  # noqa: E402,F401
from hook_targets import _hook_commands, unresolvable_hook_targets  # noqa: E402,F401  (#1307)
from manifest import (  # noqa: E402
    ManifestError, Project, check_prefix_agreement, load, prefixes,
)

#: The checkout this module happens to live in. Fine for reading; NEVER the
#: source to point another repo's symlinks at.
_THIS_CHECKOUT = Path(__file__).resolve().parents[2]


def platform_source() -> Path:
    """The CANONICAL platform checkout that directives are linked from.

    Not `_THIS_CHECKOUT`. `sync_rules.py` symlinks `<project>/.claude/rules/*`
    at `<the root it was run from>/rules`, so running this tool out of an
    implementation worktree points every onboarded repo's rules and agents at
    that worktree -- and they all dangle the moment it is deleted.

    That is not hypothetical: it happened during this issue's own AC5 backfill.
    32 symlinks across four repos were repointed at `/tmp/forge-498-impl`,
    silently, because `.claude/rules/.gitignore` hides them from `git status`
    and `check_directives` SKIPs the platform repo so it would never have
    reported its own.

    Resolved from the manifest's `harmonic-forge` entry, which is the one place
    that records where the real checkout is. Falls back to this checkout only
    when the manifest has no such entry, and says so rather than guessing.
    """
    for project in load():
        if project.checkout is not None and _is_platform(project.checkout):
            return project.checkout
    return _THIS_CHECKOUT

#: Status glyphs. `SKIP` exists so "not applicable to this project" never reads
#: as either a pass or a failure -- a projected repo with no checkout has no
#: worktrees to be missing. `WARN` (harmonic-forge#802) is neither: a real
#: finding worth surfacing, but one this tool deliberately never turns into
#: a FAIL -- either because false-positiving it would be worse than missing
#: it (an unreadable workflow shape), or because acting on it is an explicit
#: operator decision this tool does not make for them (requiring a check on
#: `main`).
OK, FAIL, SKIP, WARN = "ok", "FAIL", "skip", "WARN"


@dataclass
class Check:
    name: str
    status: str
    detail: str = ""

    def line(self) -> str:
        mark = {OK: "  ok  ", FAIL: " FAIL ", SKIP: " skip ", WARN: " warn "}[self.status]
        return f"[{mark}] {self.name}" + (f" — {self.detail}" if self.detail else "")


def _settings_path() -> Path:
    return Path(os.environ.get("CLAUDE_CONFIG_DIR", Path.home() / ".claude")) / "settings.json"


def _is_platform(checkout: Path) -> bool:
    """Is this checkout the platform repo itself?

    Detected by STRUCTURE, not by comparing against `PLATFORM_ROOT`. This
    module runs from whatever worktree it was checked out into, so a path
    comparison says "not the platform" whenever the tool is run from a
    worktree -- which is every time it is developed or gated.
    """
    return (checkout / "3-lane-protocol.md").is_file() and (checkout / "sync_rules.py").is_file()


def check_checkout(project: Project) -> Check:
    if project.checkout is None:
        return Check("checkout", SKIP, "no path declared (projected repo)")
    if not (project.checkout / ".git").exists():
        return Check("checkout", FAIL, f"{project.checkout} is not a git checkout")
    return Check("checkout", OK, str(project.checkout))


#: harmonic-forge#746 AC2. Commits behind origin/main a lane worktree may
#: trail before being flagged stale. Chosen small rather than zero: a
#: worktree naturally lags by a handful of commits between one merge and the
#: next lane launch, and zero-tolerance would flag that constantly instead of
#: the actual failure mode -- drift nobody notices because nothing ever
#: reports it. Ten is enough headroom for "just merged, not yet relaunched"
#: while catching real drift (this issue's own live case was 35-90) long
#: before it compounds into stale hooks/posting guards silently in effect.
STALE_WORKTREE_BEHIND_THRESHOLD = 10


@dataclass
class WorktreeCurrency:
    state: str
    detail: str
    failing: bool


def worktree_commit_currency(path: Path, sha: str) -> WorktreeCurrency:
    """One worktree's commit currency against origin's main
    (harmonic-forge#746 AC1/AC3/AC4/AC5), given as `sha`
    (harmonic-forge#1650): the commit `resolve_remote_main` proved, never the
    name `origin/main`, which reads the local tracking ref.

    Caller resolves and fetches first (`check_worktrees` does) -- this never fetches
    itself, so repeated verify runs stay read-only and cheap, matching
    `_worktree_is_safe_to_advance`'s own read-only contract. This function
    never writes to the worktree either way; "detected" and "advanced" are
    two different capabilities on purpose (AC3/AC4 -- see the issue).

    `.failing` is computed here, independently of which descriptive `.state`
    label applies, specifically because staleness and dirtiness are NOT
    mutually exclusive (preclose finding: a first version returned `"dirty"`
    as a terminal state, so a worktree 90 behind with one stray edit read
    `ok` -- the dirty state silently swallowed the stale one). Both are
    reported in `.detail` when both apply; `.failing` is true if either is.

    `state` is one of:
    - `"current"` -- behind the threshold, nothing to report.
    - `"stale"` -- behind `origin/main` past `STALE_WORKTREE_BEHIND_THRESHOLD`.
      Applies on a branch too, if that branch's tip has already merged (or
      never diverged) -- "on a branch" alone does not exempt a worktree
      whose branch carries no unmerged commits (preclose finding: the
      original branch short-circuit exempted every branch worktree from
      measurement, not just genuinely unmerged ones).
    - `"branch"` -- on a branch that IS ahead of `origin/main` (genuinely
      unmerged/in-flight). AC5: behind-main is the wrong predicate for that
      worktree, so it is never scored as stale -- but the behind-count is
      still reported in `.detail`, per AC2's "every lane worktree" wording.
    - `"detached-orphan"` -- detached HEAD carrying commits no branch (local
      or remote) contains. AC3's live test case.
    - `"dirty"` -- uncommitted changes, and otherwise current. Reported,
      never silently folded into a verdict that would suggest it is safe to
      touch.
    - `"no-git"` -- `path` carries no `.git` at all, i.e. it is not a git
      worktree. Never failing: this is what many of this suite's own
      synthetic fixtures look like, and "not a worktree" is `check_worktrees`'
      existence check's job to catch, not this function's.
    - `"unreadable"` -- `path` IS a git worktree (`.git` present) but a git
      command still failed -- a genuinely broken worktree, and failing
      (preclose finding: an earlier version fail-opened on every
      "could not measure" case, indistinguishable from `"no-git"`, which
      would have hidden a real corrupt worktree in production).
    """
    if not (path / ".git").exists():
        return WorktreeCurrency("no-git", "not a git worktree", False)

    status = _run(["git", "-C", str(path), "status", "--porcelain"])
    if status[0] != 0:
        return WorktreeCurrency("unreadable", "could not read status", True)
    dirty = bool(status[1].strip())

    head_ref = _run(["git", "-C", str(path), "symbolic-ref", "-q", "HEAD"])
    on_branch = head_ref[0] == 0
    branch = head_ref[1].strip().removeprefix("refs/heads/") if on_branch else None

    behind = _run(["git", "-C", str(path), "rev-list", "--count", f"HEAD..{sha}"])
    ahead = _run(["git", "-C", str(path), "rev-list", "--count", f"{sha}..HEAD"])
    if behind[0] != 0 or ahead[0] != 0:
        return WorktreeCurrency("unreadable",
                                "could not compute ahead/behind origin/main", True)
    behind_n = int(behind[1].strip() or 0)
    ahead_n = int(ahead[1].strip() or 0)
    dirty_suffix = ", uncommitted changes" if dirty else ""
    where = f"on {branch}, " if branch else ""

    if on_branch and ahead_n:
        detail = f"{where}{ahead_n} ahead, {behind_n} behind (unmerged, not scored){dirty_suffix}"
        return WorktreeCurrency("branch", detail, False)

    if not on_branch and ahead_n:
        # `for-each-ref`, not `branch -a --contains`: the latter prints a
        # `* (no branch)` pseudo-line for the detached HEAD itself on every
        # detached worktree, which made `contains[1].strip()` non-empty
        # unconditionally and this branch never fired (caught by this
        # issue's own test).
        contains = _run(["git", "-C", str(path), "for-each-ref", "--contains", "HEAD",
                         "refs/heads", "refs/remotes"])
        if contains[0] == 0 and not contains[1].strip():
            detail = f"{ahead_n} ahead, {behind_n} behind, no branch contains HEAD{dirty_suffix}"
            return WorktreeCurrency("detached-orphan", detail, True)

    stale = behind_n > STALE_WORKTREE_BEHIND_THRESHOLD
    if dirty and stale:
        return WorktreeCurrency(
            "stale", f"{where}{behind_n} behind origin/main{dirty_suffix}", True)
    if dirty:
        return WorktreeCurrency(
            "dirty", f"{where}{behind_n} behind origin/main{dirty_suffix}", False)
    if stale:
        return WorktreeCurrency("stale", f"{where}{behind_n} behind origin/main", True)
    return WorktreeCurrency(
        "current", f"{where}{behind_n} behind origin/main" if behind_n else f"{where}current",
        False)


def check_worktrees(project: Project) -> Check:
    """harmonic-forge#746 AC6: `<repo>-release` (and any other non-lane
    worktree) is excluded from this check by construction, not by omission
    -- `Project.worktrees` only ever names `<repo>-lane{2,3}` (see
    `manifest.Project.worktrees`/`worktree_names`), the same scope
    `check_hooks`/`advance_stale_worktrees` already use. A `-release`
    worktree is not a lane worktree the protocol launches sessions into, so
    it is out of scope for the same reason the main checkout itself is."""
    if project.checkout is None:
        return Check("lane worktrees", SKIP, "no checkout")
    missing = [p for p in project.worktrees if not p.exists()]
    if missing:
        return Check("lane worktrees", FAIL,
                     "missing: " + ", ".join(p.name for p in missing))
    lanes = " + ".join(path.name.rsplit("-", 1)[-1] for path in project.worktrees)
    functional = _run(["git", "-C", str(project.checkout), "rev-parse", "--git-dir"])
    if functional[0] != 0:
        # Not a functional git checkout -- `.git` existing as a bare
        # directory is not enough proof (this suite's own non-git-backed
        # synthetic fixtures use exactly that shape: `mkdir`, no `git
        # init`). Existence is all that can be verified here, same as the
        # predecessor check.
        return Check("lane worktrees", OK, f"{lanes} present")
    # harmonic-forge#746 AC1: measure commit currency alongside existence --
    # a worktree present but 90 commits behind used to read identically to
    # one that is current. Fetch once, up front, so every worktree's
    # ahead/behind below is computed against the same origin/main snapshot.
    # The fetch's own exit code is checked (preclose finding: a discarded
    # fetch failure meant every worktree was silently compared against
    # whatever origin/main ref happened to already be on disk -- a stale
    # ref made 90-behind worktrees compute "0 behind" and read green).
    # harmonic-forge#1650: and counted against the SHA origin's main resolves
    # to, never the local `refs/remotes/origin/main`, which a fetch refreshes
    # only when the clone's refspec covers main (absent in a single-branch
    # clone of another branch).
    sha, reason = resolve_remote_main(project.checkout, fetch=True)
    if sha is None:
        return Check("lane worktrees", FAIL,
                     f"{lanes} present; could not fetch origin/main: {reason}")
    findings = []
    failing = False
    for path in project.worktrees:
        currency = worktree_commit_currency(path, sha)
        findings.append(f"{path.name}: {currency.detail}")
        failing = failing or currency.failing
    detail = f"{lanes} present; " + "; ".join(findings)
    return Check("lane worktrees", FAIL if failing else OK, detail)


def check_protocol(project: Project) -> Check:
    """Every declared project carries the inputs portable lane tooling reads."""
    if project.protocol is None:
        return Check("protocol", FAIL, "missing [project.protocol] in projects.toml")
    state = "Lane 3 enabled" if project.protocol.runs_lane3 else "Lane 3 disabled"
    return Check("protocol", OK, state)


def check_lane_tasks(project: Project) -> Check:
    """Do the lane tasks this repo DECLARES actually exist in its mise.toml?

    `check_protocol` above confirms a `[project.protocol]` block is present. It
    never confirmed the task names inside it resolve, so `projects.toml` could
    claim -- and did claim, for two repos -- `onboarded = true` /
    `runs_lane3 = true` while almost none of the lane task layer existed
    (harmonic-forge#730). The only signal was a Lane 1 session running
    `mise run l1-post` and getting "task not found".

    **Resolves the DECLARED name, never a hardcoded one.** A repo is free to
    call its lane-comment task something else; reading `protocol.<x>_task` is
    what makes this a check of the repo's own claim rather than of a convention.

    **Verifies the source, never the body** (harmonic-forge#2264). In a repo that
    includes the shared file, each of the five comes from there or from the repo's
    own version, which the repo lists in `lane_task_overrides`. A repo with no
    include is checked by name only, and warned when it still holds a pasted copy.
    """
    if project.protocol is None:
        return Check("lane tasks", SKIP, "no [project.protocol]")
    if project.checkout is None:
        return Check("lane tasks", SKIP, "no checkout")
    mise = project.checkout / "mise.toml"
    if not mise.is_file():
        return Check("lane tasks", FAIL, f"no mise.toml in {project.checkout}")

    declared = {
        "l1_post_task": project.protocol.l1_post_task,
        "lane_comment_task": project.protocol.lane_comment_task,
        "gate_checkout_task": project.protocol.gate_checkout_task,
        "lane3_begin_task": project.protocol.lane3_begin_task,
        "lane3_end_task": project.protocol.lane3_end_task,
    }
    if project.protocol.lane3_env_task:
        # harmonic-forge#875: a declared-but-absent task refuses every `lane3`
        # launch, so it is checked like the five required names.
        declared["lane3_env_task"] = project.protocol.lane3_env_task
    if project.protocol.lane3_preflight_task:
        # harmonic-forge#1409: the sweep refuses while the declared task is
        # missing from Lane 3's worktree. That check asks `mise tasks ls`; this
        # one reads mise.toml text, so a task defined only in a file task or
        # `.config/mise.toml` reads missing here while the sweep passes. The
        # asymmetry is deliberate: onboarding checks the declaration where the
        # other lane tasks live, and the sweep remains the authority.
        declared["lane3_preflight_task"] = project.protocol.lane3_preflight_task
    if project.protocol.runs_lane3:
        # harmonic-forge#800: `l1-post --kind ready-for-l3` runs `mise run check`
        # unconditionally (tools/gh/l1_post.py:1549), with no fallback -- a
        # runs_lane3 repo missing this literal task name reports "onboarded,
        # green" while no issue in it can ever reach Lane 3 (found live on
        # openclaw-projects#21).
        declared["check_task"] = "check"
    text = mise.read_text(encoding="utf-8")
    try:
        parsed = tomllib.loads(text)
    except tomllib.TOMLDecodeError as exc:
        return Check("lane tasks", FAIL, f"{mise} does not parse: {exc}")
    if lane_tasks.has_include(parsed):
        return _check_included_tasks(project, declared)
    present = lane_tasks.task_names(text)
    missing = {field: name for field, name in declared.items() if name not in present}
    if missing:
        return Check("lane tasks", FAIL, f"declared but absent from mise.toml: {_named(missing)}")
    problems = [lane_comment_problem(mise, project.protocol.lane_comment_task)]
    if lane_tasks.has_block(text):
        problems.append("mise.toml holds a pasted copy of the lane tasks, which no fix reaches; "
                        "remove it and run forge-onboard --apply, which includes the shared ones")
    problems = [p for p in problems if p]
    if problems:
        return Check("lane tasks", WARN, "; ".join(problems))
    return Check("lane tasks", OK, f"{len(declared)} declared task(s) resolve")


def _named(fields: dict[str, str]) -> str:
    return ", ".join(f"{name} ({field})" for field, name in sorted(fields.items()))


def _shared_names(project: Project) -> dict[str, str]:
    """`{shared task name: the name this repo declares for it}`."""
    p = project.protocol
    return {"l1-post": p.l1_post_task, "lane-comment": p.lane_comment_task,
            "gate-checkout": p.gate_checkout_task, "lane3-begin": p.lane3_begin_task,
            "lane3-end": p.lane3_end_task}


def _renamed_and_absent(project: Project, present: set[str]) -> str | None:
    """Why the include cannot serve a repo that calls a shared task something else."""
    absent = [f"{name} (shared as {shared})" for shared, name in _shared_names(project).items()
              if name != shared and name not in present]
    return (f"write by hand in mise.toml: {', '.join(absent)}; an include cannot rename a task"
            if absent else None)


def _check_included_tasks(project: Project, declared: dict[str, str]) -> Check:
    """The check for a repo that includes the shared file: ask mise where each
    declared task comes from (harmonic-forge#2264). mise itself says nothing when
    the shared file is not there. `config_sources` names every file that shaped a
    task: a local table with no `run` changes the shared one, and shows only there."""
    try:
        result = subprocess.run(["mise", "tasks", "ls", "--json", "--hidden"], cwd=project.checkout,
                                capture_output=True, text=True, timeout=60)
        if result.returncode != 0:
            # All of it: for an untrusted repo, only the later lines say so.
            return Check("lane tasks", FAIL, "mise cannot load this repo's tasks: "
                         + (" ".join(result.stderr.split()) or f"exit {result.returncode}"))
        source = {str(t["name"]): {Path(s).resolve() for s in (t["source"], *t["config_sources"])}
                  for t in json.loads(result.stdout)}
    except (OSError, subprocess.TimeoutExpired, ValueError, KeyError, TypeError) as exc:
        return Check("lane tasks", FAIL, f"mise could not list this repo's tasks: {exc}")

    expected = lane_tasks.included_file()
    try:
        in_env = bool(os.environ.get("HARMONIC_FORGE_ROOT"))
        forge = None if in_env else instance.forge_root()
    except (OSError, ValueError) as exc:
        return Check("lane tasks", FAIL, f"the forge root cannot be read: {exc}")
    if not in_env and forge is None:
        return Check("lane tasks", FAIL, "no forge root is set, so the tasks refuse to run; set "
                     "HARMONIC_FORGE_ROOT, or forge_root in instance.toml")
    if forge and forge.resolve() != expected.parents[2].resolve():
        return Check("lane tasks", FAIL, f"the include reads {expected}, but forge_root in instance.toml "
                     f"is {forge}; set HARMONIC_FORGE_ROOT to it")
    if not expected.is_file():
        return Check("lane tasks", FAIL, f"the shared lane tasks are not there: {expected}")
    renamed = _renamed_and_absent(project, set(source))
    if renamed:
        return Check("lane tasks", FAIL, renamed)
    missing = {field: name for field, name in declared.items() if name not in source}
    if missing:
        return Check("lane tasks", FAIL, f"declared but absent: {_named(missing)}")

    own = {name for shared, name in _shared_names(project).items()
           if name == shared and source[name] != {expected.resolve()}}
    unlisted = sorted(own - set(project.protocol.lane_task_overrides or ()))
    problems = []
    if unlisted:
        named = ", ".join(f"{name} (from {' and '.join(sorted(map(str, source[name])))})" for name in unlisted)
        problems.append(f"does not come only from the shared file: {named}; remove the repo's version, "
                        "or list it in lane_task_overrides in projects.toml")
    comment = project.protocol.lane_comment_task
    if comment not in unlisted and (comment in own or comment != "lane-comment"):
        problems.append(lane_comment_problem(project.checkout / "mise.toml", comment))
    problems = [p for p in problems if p]
    if problems:
        return Check("lane tasks", WARN, "; ".join(problems))
    return Check("lane tasks", OK, f"{len(declared)} declared task(s) resolve")


def _without_description(task: dict) -> dict:
    """One mise task's table without its `description`, which runs nothing."""
    return {k: v for k, v in task.items() if k != "description"}


def _task_entry(text: str, task: str) -> dict:
    return _without_description(tomllib.loads(text)["tasks"][task])


def lane_comment_problem(mise: Path, task: str) -> str | None:
    """Why this repo's lane-comment task cannot be vouched for, or None
    (harmonic-forge#1920). A post needs a dry run whose arguments match it, so
    a wrapper that refuses `--dry-run`, or adds, drops or splits an argument,
    never posts. The task must equal harmonic-forge's own or the shared one;
    nothing about it is inferred. The caller warns and does not fail, as a repo
    may own another form. Limit: it reads this task's text only, not a file-level
    `[env]` or another mise file."""
    try:
        if _task_entry(mise.read_text(encoding="utf-8"), task) in (
                _task_entry((_THIS_CHECKOUT / "mise.toml").read_text(encoding="utf-8"), "lane-comment"),
                _without_description(lane_tasks.shared_tasks()["lane-comment"])):
            return None
    except (tomllib.TOMLDecodeError, KeyError, AttributeError, TypeError):
        pass
    return (f"{task}: not the standard task text; check by hand that it passes every argument "
            "through unchanged, or a post may never match its dry run")


def check_gate_adapter(project: Project) -> Check:
    """A Lane 3 repo either has an adapter manifest or says it needs none.

    ADR-008's capabilities (`residue_sweep`, `lease`, `merge_target_check`,
    `tier_w_message`) are graph/database/live-service concepts, and a repo that
    owns none of those genuinely needs no manifest -- cymagraph-infra
    provisions infrastructure, openclaw-projects is a prototyping ground.

    What is outlawed is SILENCE (harmonic-forge#730 DJC 2). An absent file with
    no declaration is indistinguishable from an oversight, which is this
    issue's own complaint one level up. So a `runs_lane3 = true` repo must
    carry either the manifest or an explicit `needs_gate_adapter = false`, and
    a repo with neither fails. A manifest that declares nothing counts as absent.
    """
    if project.protocol is None or not project.protocol.runs_lane3:
        return Check("gate adapter", SKIP, "no Lane 3")
    if project.checkout is None:
        return Check("gate adapter", SKIP, "no checkout")
    manifest_file = project.checkout / ".claude" / "gate-adapter.json"
    try:
        declared = set(json.loads(manifest_file.read_text(encoding="utf-8"))) - {"$schema"}
    except (OSError, ValueError, TypeError):
        declared = set()
    if declared:
        return Check("gate adapter", OK, "declared in .claude/gate-adapter.json")
    if project.protocol.needs_gate_adapter is False:
        return Check("gate adapter", OK, "declared unnecessary for this repo")
    return Check("gate adapter", FAIL,
                 "runs_lane3 = true but .claude/gate-adapter.json declares no adapter and there is no "
                 "needs_gate_adapter = false declaration")


#: A YAML anchor (`&name`) or alias (`*name`) reference anywhere in the file.
#: Its presence means a job's actual steps may not be written where they
#: appear to be, which is exactly the shape this stdlib scan cannot read
#: confidently (harmonic-forge#802).
_YAML_ANCHOR_OR_ALIAS_RE = re.compile(r"(^|\s)[&*][A-Za-z_][\w-]*")
_JOB_KEY_RE = re.compile(r"^  ([A-Za-z_][\w-]*):\s*(#.*)?$")
_JOB_NAME_VERIFY_RE = re.compile(r"^\s*name:\s*verify\s*(#.*)?$")
_RUN_BLOCK_RE = re.compile(r"run:\s*\|")


def _ci_check_shape(text: str) -> str | None:
    """`'ok'`, `'warn'`, or `None` (fail) for whether a workflow's `verify`
    job runs `mise run ci-check` (harmonic-forge#802).

    A stdlib line scan, deliberately -- PyYAML is not a forge dependency and
    would be new surface just for this check. Reads the common shape
    confidently: a top-level job keyed `verify:` (or carrying a `name:
    verify` line), whose block contains the literal `mise run ci-check`. A
    YAML anchor/alias anywhere in the file is a shape this scan cannot read
    confidently at all -- `warn`. Within a matched job, a `run: |` block is
    only ambiguous (`warn`, not a false `fail`) when it plausibly names
    `mise` at all -- the split-command case this exists for. A `verify` job
    with NO `mise` anywhere in it (an old-style inline-command workflow, the
    exact pre-#802 shape) is confidently NOT running `ci-check` -- `fail`,
    not a warn that would let a workflow needing the actual fix read as
    merely "unclear."
    """
    if _YAML_ANCHOR_OR_ALIAS_RE.search(text):
        return "warn"

    lines = text.splitlines()
    job_starts = [i for i, line in enumerate(lines) if _JOB_KEY_RE.match(line)]
    if not job_starts:
        return None
    job_starts.append(len(lines))

    for idx in range(len(job_starts) - 1):
        start, end = job_starts[idx], job_starts[idx + 1]
        block = lines[start:end]
        key_match = _JOB_KEY_RE.match(lines[start])
        job_key = key_match.group(1) if key_match else None
        has_verify_name = any(_JOB_NAME_VERIFY_RE.match(line) for line in block)
        if job_key != "verify" and not has_verify_name:
            continue
        # Comment lines are excluded from the "mise" search below -- a
        # comment merely mentioning mise (e.g. explaining a design choice)
        # is not evidence the job actually runs it, and reading it as such
        # is exactly the false-WARN this scan must not produce on the real
        # pre-#802 harmonic-forge workflow, which has exactly such a comment.
        code_lines = [line for line in block if not line.strip().startswith("#")]
        block_text = "\n".join(block)
        code_text = "\n".join(code_lines)
        if "mise run ci-check" in code_text:
            return "ok"
        if _RUN_BLOCK_RE.search(block_text) and "mise" in code_text:
            return "warn"
        return None
    return None


def check_ci(project: Project) -> Check:
    """Does this repo's CI run `mise run ci-check` (harmonic-forge#802)?

    Every onboarded repo's `verify` CI job runs `mise run ci-check`, the
    single CI-runnable definition -- never a mirrored command list, which is
    exactly the drift that turned hrse `main` red three times
    (hrse#972/#2010). A repo may instead declare `ci_parity_task` (hrse) for
    its own drift-checked mirror; that declaration is trusted here, not
    re-verified -- the parity tool it names is what actually re-verifies it.

    Only applies to `runs_lane3 = true` projects: CI is a Lane 3 gate
    concern, and a repo with no Lane 3 worktree has no gate result to unblock.
    """
    if project.protocol is None or not project.protocol.runs_lane3:
        return Check("ci", SKIP, "no Lane 3")
    if project.checkout is None:
        return Check("ci", SKIP, "no checkout")
    if project.protocol.ci_parity_task:
        return Check("ci", OK, f"declared ci_parity_task={project.protocol.ci_parity_task!r}")

    workflows_dir = project.checkout / ".github" / "workflows"
    if not workflows_dir.is_dir():
        return Check("ci", FAIL, "no .github/workflows/ directory")
    workflow_files = sorted(workflows_dir.glob("*.yml")) + sorted(workflows_dir.glob("*.yaml"))
    if not workflow_files:
        return Check("ci", FAIL, "no .github/workflows/*.y(a)ml files")

    warned: str | None = None
    for wf in workflow_files:
        shape = _ci_check_shape(wf.read_text(encoding="utf-8"))
        if shape == "ok":
            return Check("ci", OK, f"{wf.name}: verify runs mise run ci-check")
        if shape == "warn" and warned is None:
            warned = wf.name
    if warned:
        return Check("ci", WARN, f"{warned}: shape not confidently readable by the line scan")
    return Check("ci", FAIL, "no verify job running mise run ci-check found")


def check_branch_protection(project: Project) -> Check:
    """Is the repo's CI check required on `main` (harmonic-forge#802)?

    WARN only, never FAIL, never OK-by-default (AC3): requiring a check on
    `main` is an explicit per-repo operator decision (Marc for vitalharmony
    repos, Matt for LeasePAL-ML), not something onboarding enforces on its
    own. A `gh api` lookup failure (unprotected branch, no auth, no network)
    all collapse to the same WARN -- this check exists to surface the gap,
    never to block on it or on its own inability to look.
    """
    if project.protocol is None or not project.protocol.runs_lane3:
        return Check("branch protection", SKIP, "no Lane 3")
    if project.repo is None:
        return Check("branch protection", SKIP, "no repo")
    # The required-context name is always the job name, "verify" -- unlike
    # `check_ci`'s `ci_parity_task`, which only substitutes the mise task run
    # *inside* that job and never the job/context name itself (harmonic-forge#802 FAIL:
    # hrse declares `ci_parity_task="ci-parity-check-command-sets"` but its
    # real required status check on main is "verify").
    required_name = "verify"
    result = subprocess.run(
        ["gh", "api", f"repos/{project.repo}/branches/main/protection",
         "--jq", ".required_status_checks.contexts // [] | join(\",\")"],
        capture_output=True, text=True, timeout=15,
    )
    if result.returncode != 0:
        return Check("branch protection", WARN, "main is unprotected (or protection could not be read)")
    contexts = result.stdout.strip()
    if required_name in contexts.split(","):
        return Check("branch protection", OK, f"{required_name!r} required on main")
    return Check("branch protection", WARN, f"{required_name!r} not required on main")


def check_directives(project: Project) -> Check:
    if project.checkout is None:
        return Check("directives", SKIP, "no checkout")
    # The platform repo is the SOURCE of the directives every other repo links
    # to. It carries `rules/`, not `.claude/rules/`, and reporting that as a
    # failure told the operator to sync harmonic-forge against itself.
    if _is_platform(project.checkout):
        # It IS the source, so it has no `.claude/rules/` of platform rules to
        # link -- but it does carry `.claude/agents/` links back into itself,
        # and a blanket SKIP here is why 8 of its own symlinks pointed at a
        # `/tmp` worktree with nothing reporting it.
        agents = project.checkout / ".claude" / "agents"
        strays = [p.name for p in agents.iterdir()
                  if p.is_symlink() and not p.resolve().exists()] if agents.is_dir() else []
        if strays:
            return Check("directives", FAIL,
                         "platform repo, dangling agent link(s): " + ", ".join(sorted(strays)))
        return Check("directives", SKIP, "platform repo — it is the source")
    rules = project.checkout / ".claude" / "rules"
    dangling = [p.name for p in rules.iterdir()
                if p.is_symlink() and not p.resolve().exists()] if rules.is_dir() else []
    if dangling:
        return Check("directives", FAIL, "dangling: " + ", ".join(sorted(dangling)))
    captured = io.StringIO()
    try:
        with contextlib.redirect_stderr(captured):
            delivered = forge_onboard_skills.load_sync_rules(platform_source())._verify_rules(project.checkout)
    except Exception as exc:  # noqa: BLE001 -- reported, never swallowed
        return Check("directives", FAIL, f"cannot check the rules: {exc}")
    if not delivered:
        return Check("directives", FAIL, captured.getvalue().splitlines()[0])
    return Check("directives", OK, "every platform rule is delivered")


def check_entrypoint(project: Project) -> Check:
    if project.checkout is None:
        return Check("entrypoint", SKIP, "no checkout")
    present = [n for n in ("CLAUDE.md", "AGENTS.md")
               if (project.checkout / n).is_file()]
    if "CLAUDE.md" not in present:
        return Check("entrypoint", FAIL, "no CLAUDE.md")
    return Check("entrypoint", OK, ", ".join(present))


#: `SessionStart` sources a wake-up hook must match to actually reach a lane
#: session (harmonic-forge#560). `compact` is deliberately NOT here: it has its
#: own entry running `compaction_marker.py`, whose `build_context()` already
#: carries a wake-up line, so matching it in both injects twice.
WAKEUP_SOURCES = ("startup", "resume", "clear", "fork")


def _matcher_covers(matcher: str | None, source: str) -> bool:
    """Does this matcher match this source?

    A hook `matcher` is a REGEX, not a pipe-delimited list — `startup|resume`
    only looks like one. Splitting on "|" and testing membership got the common
    case right and every other case wrong: `".*"`, `"clear|fork"` combined with
    a second block, or an OMITTED matcher (which matches everything) all read
    as covering nothing. An omitted or empty matcher is the match-all case.
    """
    if matcher in (None, "", "*"):
        return True
    try:
        # UNANCHORED, because that is what Claude Code does: dispatch is
        # `new RegExp(matcher).test(source)` (verified in the installed binary,
        # 2.1.267), with an invalid pattern logged and treated as no match.
        # `re.fullmatch` here would be stricter than the runtime and report a
        # gap for a matcher that actually fires — a check that disagrees with
        # the thing it checks is worse than no check.
        return re.search(matcher, source) is not None
    except re.error:
        # An unparseable matcher matches nothing, which is itself the finding.
        return False


def sessionstart_source_gaps(hooks: dict) -> list[str]:
    """Sources no `belt_wakeup.py` entry covers.

    harmonic-forge#560. `belt_wakeup.py` shipped wired as `startup|resume`, and
    `clear` is a DISTINCT source rather than a variant of `startup` — so the
    hook was silent for `lane<N> /clear`, which is how the operator actually
    starts lane sessions across all three lanes. Nothing failed; it simply
    never fired, and a fresh Lane 1 session opened by asserting it had no lane
    while `LANE=1` sat in its environment.

    Coverage is accumulated across EVERY block naming the hook, not read off
    the first one. Returning on the first match reported a settings file that
    splits the hook over two blocks as covering only what the first block
    listed — and this same change establishes the two-block shape, by adding a
    second `SessionStart` block for `compaction_marker.py` to two repos.

    Checked in the per-repo onboarding report rather than only in
    harmonic-forge's own unit tests: a repo's tests can only speak for that
    repo, and this is precisely the partial-distribution class #540 exists for.
    An empty list is full coverage; a repo that does not wire the hook at all
    returns an empty list too, because absent is a different finding from
    mis-matched.
    """
    matchers: list[str | None] = []
    for block in hooks.get("SessionStart") or []:
        if not isinstance(block, dict):
            continue
        commands = " ".join(h.get("command", "") for h in block.get("hooks") or []
                            if isinstance(h, dict))
        if "belt_wakeup.py" in commands:
            matchers.append(block.get("matcher"))
    if not matchers:
        return []
    return [s for s in WAKEUP_SOURCES
            if not any(_matcher_covers(m, s) for m in matchers)]


def _lane_hookset_module():
    """`tools/lane/lane_hookset.py`, loaded by path: `tools/lane` is not put on
    sys.path, so none of its modules can shadow one of this directory's."""
    import importlib.util
    spec = importlib.util.spec_from_file_location(
        "lane_hookset", _THIS_CHECKOUT / "tools" / "lane" / "lane_hookset.py")
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


@functools.cache
def _lane3_marker_module():
    """`tools/lane/lane3_marker.py`, loaded by path as `_lane_hookset_module`
    loads its module, at most once per process (harmonic-forge#1692): each
    load runs `lane3_marker.py`'s `sys.path.insert` of `tools/gate`, and the
    worktree guard calls this once per worktree."""
    import importlib.util
    spec = importlib.util.spec_from_file_location(
        "lane3_marker", _THIS_CHECKOUT / "tools" / "lane" / "lane3_marker.py")
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def _lane_set() -> tuple[dict, str | None]:
    """(set, error). The set is validated and rendered as the launcher's
    `build` does, from the one launch view (`instance.launch_view` over
    `platform_source()`, the launcher's checkout) for both the set file and
    the root, never this checkout's set, so `check_hooks` and
    `stale_worktree_hook_gaps` compare the commands a lane runs
    (harmonic-forge#1526 sticky-wicket B1). A set that does not load is
    `({}, reason)`.

    The set is the effective one: the core set plus the overlay `instance.toml`
    declares (`lane_hook_overlay`). An undeclared or unknown overlay is the
    error, since the launcher's `build` refuses it too (harmonic-forge#1525)."""
    hookset = _lane_hookset_module()
    try:
        overlay, _config = instance.lane_hook_overlay()
        set_path, root, _source, _written = instance.launch_view(platform_source())
        data = hookset.load_effective(set_path, overlay, forge_root=root)
        try:  # lane-only belongs to the hook, whichever side is declared (harmonic-forge#2158)
            whole = hookset.load_effective(set_path, "operator", forge_root=root)
        except ValueError:  # only under "none", which launches without a usable overlay file
            return data, None
        return {**data, "lane_only": whole["lane_only"]}, None
    except (ValueError, ManifestError) as exc:  # SetError is a ValueError
        return {}, str(exc)


def _with_set(set_data: dict, hooks: dict) -> dict:
    """The hooks a lane session runs: the set's, then the project's, per event."""
    union: dict = {}
    for source in (set_data.get("hooks") or {}, hooks):
        for event, blocks in source.items():
            if isinstance(blocks, list):
                union.setdefault(event, []).extend(blocks)
    return union


#: Frozen `.claude/settings.json` hook snapshots (`lane_hookset.py freeze`),
#: each naming the repo it was frozen from in `source.repo`.
HOOK_SNAPSHOT_DIR = _THIS_CHECKOUT / "tools" / "lane" / "testdata"


def frozen_hook_snapshot(repo: str | None) -> dict | None:
    """The frozen hook snapshot whose `source.repo` is `repo`, or None.

    Only HRSE2 and harmonic-forge carry one; a project without one has no floor
    here (stated as a residual in `_cli_launch.sh`)."""
    if not repo:
        return None
    for path in sorted(HOOK_SNAPSHOT_DIR.glob("*_hooks_snapshot.json")):
        try:
            data = json.loads(path.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            continue
        if isinstance(data, dict) and (data.get("source") or {}).get("repo") == repo:
            return data
    return None


def snapshot_floor_gaps(project: Project, set_data: dict, hooks: dict) -> list[str]:
    """Class-B snapshot entries the project's own hooks no longer carry
    (harmonic-forge#1307 pass 2 survivor 3).

    The Forge set covers a hook only in lane sessions. An entry every script of
    which the set declares `lane_only` (class A) may leave the project file; any
    other entry (class B: it acts without LANE, or is project-specific) must
    stay, since a non-lane session runs only what the file wires. Judged by the
    existing `snapshot_gaps`, with the project's hooks in the set's place and no
    exemptions: a dropped, narrowed or shortened class-B entry is a gap.
    """
    snapshot = frozen_hook_snapshot(getattr(project, "repo", None))
    if snapshot is None:
        return []
    hookset = _lane_hookset_module()
    lane_only = set(set_data.get("lane_only") or ())

    def class_a(entry: dict) -> bool:
        named = set(hookset.SCRIPT_RE.findall(entry.get("command") or ""))
        return bool(named) and named <= lane_only

    class_b = [e for e in snapshot.get("entries") or () if not class_a(e)]
    return hookset.snapshot_gaps({"hooks": hooks},
                                 {"entries": class_b, "project_specific": []})


def stale_worktree_hook_gaps(project: Project) -> list[str]:
    """Worktrees of this project whose OWN settings.json misses a source.

    The finding that nearly shipped this issue as a no-op (preclose, #560).
    `.claude/settings.json` is a TRACKED file, so every worktree carries its
    own copy of it — and the lane launchers do not run in the main checkout.
    `tools/lane/lane2` cd's into `HRSE2-lane2`, which is exactly where #560 was
    reproduced, and which sits on a DETACHED HEAD that no merge to `main` ever
    fast-forwards.

    Measured at the time of writing: seven lane worktrees across four repos,
    every one of them still `startup|resume`. Merging the fix would have left
    `lane2 /clear` — the launch the issue is entirely about — exactly as broken
    as before, while this same report printed `ok` for the one checkout nobody
    launches from.
    """
    if project.checkout is None:
        return []
    result = subprocess.run(
        ["git", "-C", str(project.checkout), "worktree", "list", "--porcelain"],
        capture_output=True, text=True, timeout=15,
    )
    if result.returncode != 0:
        return []
    declared = {path.resolve() for path in project.worktrees}
    set_data, _error = _lane_set()
    hookset = _lane_hookset_module()
    gaps = []
    for line in result.stdout.splitlines():
        if not line.startswith("worktree "):
            continue
        path = Path(line.split(" ", 1)[1])
        if path.resolve() == project.checkout or path.resolve() not in declared:
            continue
        settings = path / ".claude" / "settings.json"
        if not settings.is_file():
            continue
        try:
            data = json.loads(settings.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            continue
        hooks = data.get("hooks") if isinstance(data, dict) else None
        if not isinstance(hooks, dict):
            continue
        # harmonic-forge#1307: what the set covers is not a gap, and an entry
        # that would run a set hook twice is one.
        if (sessionstart_source_gaps(_with_set(set_data, hooks))
                or hookset.doubled(set_data, {path.name: data})[0]):
            gaps.append(path.name)
    return sorted(gaps)


def check_hooks(project: Project) -> Check:
    """Presence, shape, AND that every platform script it names resolves.

    harmonic-forge#1307: a lane session runs the Forge lane hook set plus the
    project's own hooks, so coverage (the required hooks, the wake-up sources)
    is judged over that union, a project with no hooks of its own is valid, and
    a project entry that would run a set hook twice is a failure. A set that
    does not load fails every project: every lane launch refuses with it.

    Full reconciliation still waits on harmonic-forge#324.
    """
    if project.checkout is None:
        return Check("hooks", SKIP, "no checkout")
    settings = project.checkout / ".claude" / "settings.json"
    if not settings.is_file():
        return Check("hooks", FAIL, "no .claude/settings.json")
    try:
        data = json.loads(settings.read_text(encoding="utf-8"))
    except (OSError, ValueError) as exc:
        return Check("hooks", FAIL, f"unparseable settings.json: {exc}")
    hooks = data.get("hooks") if isinstance(data, dict) else None
    # harmonic-forge#1307 pass 2 survivor 3: still a failure. The set covers a
    # lane session only; a non-lane session in this project runs what this file
    # wires, so a file with no hooks leaves it unguarded (AC3).
    if not hooks:
        return Check("hooks", FAIL, "settings.json declares no hooks block")
    if not isinstance(hooks, dict):
        hooks = {}

    set_data, set_error = _lane_set()
    hookset = _lane_hookset_module()
    union = _with_set(set_data, hooks)
    events = sorted(hooks)
    # Every gap is collected and reported together: a check that returns on its
    # first failure hides the later ones for as long as the first persists
    # (harmonic-forge#918, the same principle as hrse#2221).
    problems: list[str] = []
    if set_error:
        problems.append(f"the Forge lane hook set does not load ({set_error}) -- "
                        "every lane launch refuses until it does (harmonic-forge#1307)")
    missing = unresolvable_hook_targets(hooks)
    if missing:
        problems.append(f"{len(events)} event(s) declared, but "
                        f"{len(missing)} named script(s) do not exist: "
                        + ", ".join(missing))

    # A wake-up hook that never fires for the launch path in daily use is
    # worse than none: the report reads green and the session is unguarded.
    gaps = sessionstart_source_gaps(union)
    if gaps:
        problems.append("belt_wakeup.py matches no SessionStart source for: "
                        + ", ".join(gaps)
                        + " -- a session started that way is never told its lane "
                          "(harmonic-forge#560)")

    absent = required_hook_gaps(union)
    if absent:
        problems.append("required platform hook(s) not registered: " + ", ".join(absent)
                        + " -- register them in .claude/settings.json (harmonic-forge#918)")

    floor = snapshot_floor_gaps(project, set_data, hooks)
    if floor:
        problems.append("hooks a non-lane session needs are gone from settings.json "
                        "(frozen in its hook snapshot, not lane-only in the Forge set): "
                        + "; ".join(floor) + " (harmonic-forge#1307 AC3)")

    doubles, removable = hookset.doubled(set_data, {".claude/settings.json": data})
    if doubles:
        problems.append("entries that run a Forge lane hook twice (make each "
                        "byte-identical to tools/lane/lane_hooks.json): "
                        + "; ".join(doubles) + " (harmonic-forge#1307)")

    # The main checkout being right is not the same as the launcher's checkout
    # being right, and the launchers do not run here.
    stale = stale_worktree_hook_gaps(project)
    if stale:
        problems.append("this checkout is correct but these worktrees are not: "
                        + ", ".join(stale)
                        + " -- `.claude/settings.json` is tracked, so a detached "
                          "worktree keeps its own stale copy through any merge, "
                          "and the lane launchers run THERE (harmonic-forge#560)")
    if problems:
        return Check("hooks", FAIL, "; ".join(problems))

    # Naming the count of PreToolUse entries stops a repo with a single
    # SessionStart line from reading identically to one carrying the full guard
    # set -- the regression #547 introduced in cymagraph-infra.
    guards = len(hooks.get("PreToolUse") or [])
    set_commands = {(e, h.get("command")) for e, _m, h in hookset.handlers(set_data.get("hooks") or {})}
    own = [(e, h.get("command")) for e, _m, h in hookset.handlers(hooks)]
    from_set = sum(1 for _ in hookset.handlers(set_data.get("hooks") or {}))
    specific = sum(1 for key in own if key not in set_commands)
    detail = (f"{len(events)} event(s): {', '.join(events)}; {guards} PreToolUse matcher(s); "
              f"{from_set} from the Forge set, {specific} project-specific, "
              f"{len(removable)} removable")
    return Check("hooks", OK, detail)


def check_memory(_project: Project) -> Check:
    """User-scope, so it is the same answer for every project.

    Checked per project anyway: onboarding is not complete without it, and a
    report that omitted it would read as green while the store was unset.
    """
    settings = _settings_path()
    if not settings.is_file():
        return Check("shared memory", FAIL, f"no {settings}")
    try:
        data = json.loads(settings.read_text(encoding="utf-8"))
    except (OSError, ValueError) as exc:
        return Check("shared memory", FAIL, f"unparseable settings.json: {exc}")
    configured = data.get("autoMemoryDirectory")
    if not configured:
        return Check("shared memory", FAIL, "autoMemoryDirectory is not set")
    store = Path(configured).expanduser()
    if not store.is_dir():
        return Check("shared memory", FAIL, f"{store} does not exist")
    if not (store / ".git").exists():
        return Check("shared memory", FAIL, f"{store} is not git-tracked")
    return Check("shared memory", OK, str(store))


def check_gh_shim(_project: Project) -> Check:
    """harmonic-forge#960: R-0363's shim is linked and first on PATH. Detect-only:
    installing is the operator's action (`install_gh_shim.sh:8-10`), so `apply()`
    never calls this."""
    return forge_onboard_gh_shim.check_gh_shim(Check, platform_source())


def check_prefix(project: Project, manifest: Path | None = None) -> Check:
    """The manifest and `rules/lane-shorthand.md` must claim the same letters.

    A prefix in one and not the other is how `L2B F496` reaches the wrong
    repo — a correct-looking action against the wrong issue.

    Two defects fixed here, both of which made this report a false green:

    1. It called `check_prefix_agreement()` with no argument, so `--manifest`
       was ignored and an alternate manifest was validated against the SHIPPED
       one. A manifest claiming prefix `Q` reported `ok` at exit 0.
    2. It filtered findings to this project's own letter, which silently
       discarded every finding of the form "in lane-shorthand.md but in no
       manifest entry" — those match no project's prefix, so all six projects
       dropped them and `mise run hygiene` saw nothing.
    """
    try:
        findings = check_prefix_agreement(manifest)
    except OSError as exc:
        return Check("prefix", FAIL, f"cannot read lane-shorthand.md: {exc}")
    mine = [f for f in findings if f.startswith(f"{project.prefix}:")]
    if mine:
        return Check("prefix", FAIL, mine[0])
    # A letter claimed by the doc and by no manifest entry belongs to nobody,
    # so it is reported by the FIRST project rather than by none.
    orphans = [f for f in findings
               if not any(f.startswith(f"{p}:") for p in prefixes(manifest))]
    if orphans and project.prefix == min(prefixes(manifest)):
        return Check("prefix", FAIL, "unclaimed in projects.toml — " + "; ".join(orphans))
    return Check("prefix", OK, f"`{project.prefix}` agrees with lane-shorthand.md")


def check_identity(project: Project) -> Check:
    """harmonic-forge#804: the account slot and the git credential helper agree with the manifest."""
    return forge_onboard_identity.check_identity(project, Check)


def check_skills(project: Project) -> Check:
    """harmonic-forge#917: the declared platform skills are linked (`forge_onboard_skills`)."""
    return forge_onboard_skills.check_skills(project, Check, platform_source())


def check_board(project: Project) -> Check:
    if not project.repo:
        return Check("board", SKIP, "projected repo")
    if project.board is None:
        return Check("board", SKIP, "no board by design")
    owner, number = project.board
    return Check("board", OK, f"{owner} #{number}")


CHECKS = (check_protocol, check_lane_tasks, check_gate_adapter, check_ci, check_branch_protection,
          check_checkout, check_worktrees, check_directives, check_entrypoint, check_hooks,
          check_skills, check_memory, check_gh_shim, check_board, check_identity)


def verify(project: Project, manifest: Path | None = None) -> list[Check]:
    checks = [check(project) for check in CHECKS]
    checks.insert(-1, check_prefix(project, manifest))
    return checks


def _run(cmd: list[str]) -> tuple[int, str]:
    result = subprocess.run(cmd, capture_output=True, text=True)
    return result.returncode, (result.stderr or result.stdout).strip()


# --- The non-interactive git runner and origin's main (harmonic-forge#1650) --
# Moved here from `forge_onboard_install.py` (harmonic-forge#1532), which
# aliases these names: one runner and one resolver, never two copies.

#: `_git`'s returncode when git could not be launched at all.
GIT_LAUNCH_FAILED = 127
#: A full object name: SHA-1 (40 hex) or SHA-256 (64 hex).
_SHA = re.compile(r"^[0-9a-f]{40}(?:[0-9a-f]{24})?$")
#: No prompt of any kind (gitcredentials(7)): `GIT_TERMINAL_PROMPT` gates only
#: the terminal step, so askpass is disabled outright, ssh never uses one, and
#: Git Credential Manager is non-interactive. `GIT_SSH_COMMAND` is deliberately
#: not set: it would override an adopter's `core.sshCommand`.
NON_INTERACTIVE_ENV = {"GIT_TERMINAL_PROMPT": "0", "GIT_ASKPASS": "false",
                       "SSH_ASKPASS_REQUIRE": "never", "GCM_INTERACTIVE": "false"}


def _git_raw(args: list[str], cwd: Path | None) -> subprocess.CompletedProcess:
    """Never raises; stdout and stderr are BYTES, exactly as git wrote them
    (harmonic-forge#1532 reforge, S2). `start_new_session` detaches git (and
    any ssh it runs) from the controlling terminal, which `stdin=DEVNULL`
    alone does not. `cwd=None` passes no `-C` (`git version`)."""
    cmd = ["git", *(["-C", str(cwd)] if cwd is not None else []), *args]
    try:
        return subprocess.run(cmd, capture_output=True, stdin=subprocess.DEVNULL,
                              env={**os.environ, **NON_INTERACTIVE_ENV}, start_new_session=True)
    except OSError as exc:
        return subprocess.CompletedProcess(cmd, GIT_LAUNCH_FAILED, b"", f"cannot run git: {exc}".encode())


def _git(args: list[str], cwd: Path | None) -> subprocess.CompletedProcess:
    """`_git_raw`, decoded with no newline translation (S3): `text=True`
    would turn a CR in a path into an LF."""
    proc = _git_raw(args, cwd)
    return subprocess.CompletedProcess(proc.args, proc.returncode,
                                       proc.stdout.decode("utf-8", "surrogateescape"),
                                       proc.stderr.decode("utf-8", "surrogateescape"))


def _why(proc: subprocess.CompletedProcess) -> str:
    return (proc.stderr or proc.stdout).strip() or f"exit {proc.returncode}"


def resolve_remote_main(repo: Path, *, fetch: bool, git=None) -> tuple[str | None, str]:
    """`(sha, "")`, or `(None, reason)`; never raises (harmonic-forge#1650).

    Without `fetch`: origin's `refs/heads/main` as `git ls-remote` reports it
    (exact ref name, one line, a full SHA). With `fetch`: the same ls-remote
    runs first (its failures name a missing branch), then origin's
    `refs/heads/main` is fetched into a per-call temporary ref, and the SHA
    returned is that ref's, peeled with `rev-parse --verify <ref>^{commit}`
    (which proves the commit is here);
    the temporary ref is always deleted. That is origin's main as this fetch
    read it, with its objects here. The local `refs/remotes/origin/main` and
    FETCH_HEAD are never read: the first can be stale or absent (a
    single-branch clone, harmonic-forge#322), and both are shared with any
    other fetch in the checkout.

    `git` is the runner, looked up at call time (`_git` by default); the
    installer passes its own module's name so a test patching it still
    reaches this function."""
    git = git or _git
    proc = git(["ls-remote", "--exit-code", "origin", "refs/heads/main"], repo)
    if proc.returncode == 2:
        return None, "git ls-remote: origin has no main branch"
    if proc.returncode != 0:
        return None, f"git ls-remote --exit-code origin refs/heads/main failed: {_why(proc)}"
    exact = [line.split("\t", 1)[0] for line in proc.stdout.splitlines()
             if line.split("\t", 1)[1:] == ["refs/heads/main"]]
    if not exact:
        return None, "git ls-remote: origin has no main branch"
    if len(exact) != 1 or not _SHA.match(exact[0]):
        return None, f"git ls-remote printed {proc.stdout!r} for refs/heads/main"
    sha = exact[0]
    if not fetch:
        return sha, ""
    # Reforge epoch 2 (harmonic-forge#1650 sticky-wicket REFORGE): the SHA
    # returned is the one THIS fetch wrote, into a ref no other process
    # writes, never the ls-remote SHA checked afterwards against shared state
    # (a local object, FETCH_HEAD). The source is the full ref name, never
    # bare `main`, which resolves in DWIM order and fetches a tag `main` in
    # place of the branch. If origin's main moved since the ls-remote, the
    # fetched commit is its current tip and is the one returned; that is not
    # an error. A move after this fetch is outside what a client can see.
    temp_ref = f"refs/forge-onboard/resolve/{uuid.uuid4().hex}"
    try:
        proc = git(["fetch", "-q", "--no-tags", "origin", f"+refs/heads/main:{temp_ref}"], repo)
        if proc.returncode != 0:
            return None, f"git fetch origin main failed: {_why(proc)}"
        proc = git(["rev-parse", "--verify", "-q", f"{temp_ref}^{{commit}}"], repo)
        fetched = proc.stdout.strip() if proc.returncode == 0 else ""
        if not _SHA.match(fetched):
            return None, (f"origin/main {sha} is not here after git fetch origin main "
                          f"({_why(proc) if proc.returncode else 'no fetched ref'})")
        # `rev-parse --verify <ref>^{commit}` peels to a commit object that is
        # here, so no separate presence check is needed.
        return fetched, ""
    finally:
        git(["update-ref", "-d", temp_ref], repo)


def remote_main_resolver(repo: Path, *, fetch: bool):
    """A closure resolving origin's main at most once, on first use, and
    caching the `(sha, reason)` pair, failure included: a run that found
    origin's main unreachable never retries and writes on a later call."""
    cache: list[tuple[str | None, str]] = []

    def resolve() -> tuple[str | None, str]:
        if not cache:
            cache.append(resolve_remote_main(repo, fetch=fetch))
        return cache[0]
    return resolve


def _worktree_is_safe_to_advance(path: Path,
                                 now: float | None = None) -> tuple[bool, str]:
    """Clean, detached, and not holding a live Lane 3 gate.

    Every one of these three is a lesson rather than a precaution:

      * **clean** — a worktree with uncommitted work is somebody's work in
        progress, and `git checkout` carries uncommitted tracked changes ACROSS
        the switch rather than isolating them.
      * **detached** — a worktree on a branch is a branch owner; advancing it
        would move that ref out from under whoever holds it.
      * **no live gate** — hrse#1757. A checkout landing on a worktree mid-gate
        is exactly the incident that issue was filed for, and the Lane 1 session
        that caused it was doing precisely this: advancing lane worktrees after
        a merge. A dead owner is a stale marker and does not block; a LIVE one
        does, absolutely. A marker older than `lane3_marker`'s
        `MARKER_MAX_AGE_SECONDS` does not block either (harmonic-forge#1692):
        `lane3-end` never ran, and a live `/proc/<pid>` that old is a session
        that walked away or a reused pid, as `lane3_marker.refusal` holds.
        `now` (default `time.time()`) is injectable for tests.
    """
    status = _run(["git", "-C", str(path), "status", "--porcelain"])
    if status[0] != 0:
        return False, "could not read status"
    if status[1].strip():
        return False, "uncommitted changes"
    head = _run(["git", "-C", str(path), "symbolic-ref", "-q", "HEAD"])
    if head[0] == 0:
        return False, f"on a branch ({head[1].strip()}), not detached"
    git_dir = _run(["git", "-C", str(path), "rev-parse", "--absolute-git-dir"])
    if git_dir[0] == 0:
        marker = Path(git_dir[1].strip()) / "LANE3_ACTIVE"
        try:
            st = os.stat(marker)
        except FileNotFoundError:
            return True, "clean, detached, no live gate"
        except OSError as exc:
            # Any other failure leaves the marker unknown: refuse, as a live
            # owner does, rather than read it as absent or stale.
            code = errno.errorcode.get(exc.errno, str(exc.errno))
            return False, f"LANE3_ACTIVE unreadable ({code}: {exc.strerror})"
        if stat.S_ISREG(st.st_mode):
            age = (time.time() if now is None else now) - st.st_mtime
            if age > _lane3_marker_module().MARKER_MAX_AGE_SECONDS:
                return True, "clean, detached, LANE3_ACTIVE stale (older than 12h)"
            owner = None
            for line in marker.read_text(encoding="utf-8", errors="replace").splitlines():
                if line.startswith("owner_pid="):
                    owner = line.split("=", 1)[1].strip()
            if owner and owner.isdigit() and Path(f"/proc/{owner}").exists():
                return False, f"LANE3_ACTIVE held by live pid {owner}"
    return True, "clean, detached, no live gate"


def advance_stale_worktrees(project: Project, dry_run: bool = False,
                            resolve=None) -> list[Check]:
    """Fast-forward worktrees whose own settings.json is stale.

    harmonic-forge#560 preclose. `.claude/settings.json` is TRACKED, so every
    worktree carries its own copy, and the lane launchers run in the worktrees
    rather than the main checkout. `apply()` creates a missing worktree and
    NOTHING in this platform ever advanced an existing one — so a hook fix
    merged to `main` reached the one checkout nobody launches from, and the
    nine lane worktrees kept the broken matcher indefinitely.

    That is not a #560-specific problem. Any tracked configuration a merge
    changes has the same shape; #560 is just where it became visible.

    The target is the SHA `resolve()` names (harmonic-forge#1650), never the
    name `origin/main`, which resolves through the local tracking ref. `apply()`
    passes its own cached resolver; a direct caller gets a fresh one.

    Order (harmonic-forge#1650 preclose): the first safety pass only decides
    whether anything is advanceable, so a run with nothing to advance makes no
    network call. Resolving (ls-remote, fetch) comes next, and the safety check
    runs AGAIN immediately before each checkout, with no network call between
    that check and the write: a Lane 3 gate that started during the fetch is
    seen (hrse#1757 class).
    """
    if resolve is None:
        resolve = remote_main_resolver(project.checkout, fetch=not dry_run)
    done: list[Check] = []
    declared = {path.name: path for path in project.worktrees}
    candidates: list[tuple[str, Path]] = []
    for name in stale_worktree_hook_gaps(project):
        path = declared[name]
        safe, why = _worktree_is_safe_to_advance(path)
        if not safe:
            done.append(Check(f"worktree {name}", FAIL, f"stale, NOT advanced: {why}"))
            continue
        candidates.append((name, path))
    if not candidates:
        return done
    sha, reason = resolve()
    for name, path in candidates:
        if sha is None:
            done.append(Check(f"worktree {name}", FAIL, f"not advanced: {reason}"))
            continue
        if dry_run:
            done.append(Check(f"worktree {name}", OK, f"would advance to {sha[:12]}"))
            continue
        # The check the write relies on: after the resolve, before the
        # checkout, nothing between them touches the network.
        safe, why = _worktree_is_safe_to_advance(path)
        if not safe:
            done.append(Check(f"worktree {name}", FAIL, f"stale, NOT advanced: {why}"))
            continue
        proc = _git(["checkout", "-q", "--detach", sha], path)
        done.append(Check(f"worktree {name}", OK if proc.returncode == 0 else FAIL,
                          f"advanced to {sha[:12]} (origin/main)" if proc.returncode == 0
                          else _why(proc)))
    return done


def apply_lane_tasks(project: Project, dry_run: bool = False) -> list[Check]:
    """Add the include of the shared lane tasks to a repo that lacks any of the
    five, once, and never a copy of a task (harmonic-forge#2264).

    The repo's own version of a task stays, and mise prefers it. Text is appended,
    so the rest of the file keeps its comments and layout.
    """
    if project.protocol is None or project.checkout is None:
        return []
    mise = project.checkout / "mise.toml"
    if not mise.is_file():
        return [Check("lane tasks", FAIL, f"no mise.toml in {project.checkout}")]

    text = mise.read_text(encoding="utf-8")
    try:
        parsed = tomllib.loads(text)
    except tomllib.TOMLDecodeError as exc:
        return [Check("lane tasks", FAIL, f"{mise} does not parse, nothing written: {exc}")]
    if lane_tasks.has_include(parsed):
        return [Check("lane tasks", OK, "already present")]
    present = lane_tasks.task_names(text)
    checks: list[Check] = []
    # `check` is each repo's own, so there is no shared one to include
    # (harmonic-forge#800 preclose finding: say so, never "already present").
    if project.protocol.runs_lane3 and "check" not in present:
        checks.append(Check(
            "lane tasks", FAIL,
            f"runs_lane3=true but no `check` task in {mise} -- there is no shared one; author it "
            "by hand (see another onboarded repo's mise.toml for the shape)"))

    renamed = _renamed_and_absent(project, present)
    if renamed:
        return [*checks, Check("lane tasks", FAIL, renamed)]
    if set(_shared_names(project).values()) <= present:
        return checks or [Check("lane tasks", OK, "already present")]
    if "task_config" in parsed:
        # A first `includes` drops mise's default folders, so it must name them too.
        add = (f'to its includes, first: "{lane_tasks.INCLUDE_PATH}"' if "includes" in parsed["task_config"]
               else f"to it: includes = {json.dumps([lane_tasks.INCLUDE_PATH, *lane_tasks.DEFAULT_FOLDERS])}")
        return [*checks, Check(
            "lane tasks", FAIL, f"{mise} has its own [task_config], nothing written; add {add}")]
    if dry_run:
        return [*checks, Check("lane tasks", OK, f"would include the shared lane tasks in {mise}")]
    mise.write_text(text.rstrip("\n") + "\n\n# The shared lane tasks (harmonic-forge#2264).\n"
                    + lane_tasks.INCLUDE, encoding="utf-8")
    return [*checks, Check("lane tasks", OK, "included the shared lane tasks")]


def apply(project: Project, dry_run: bool = False) -> list[Check]:
    """Create what is missing. Idempotent: a second run changes nothing."""
    done: list[Check] = []
    if project.checkout is None or not (project.checkout / ".git").exists():
        return [Check("apply", SKIP, "no checkout to act on")]

    # origin's main, resolved at most once and only when a write needs it
    # (harmonic-forge#1650): a run with nothing to create or advance makes no
    # network call, and a failure is cached so no later step writes anyway.
    resolve = remote_main_resolver(project.checkout, fetch=not dry_run)
    for path in project.worktrees:
        if path.exists():
            done.append(Check(f"worktree {path.name}", OK, "already present"))
            continue
        sha, reason = resolve()
        if sha is None:
            done.append(Check(f"worktree {path.name}", FAIL, f"not created: {reason}"))
            continue
        if dry_run:
            done.append(Check(f"worktree {path.name}", OK, f"would create {path} at {sha[:12]}"))
            continue
        # Detached, at origin's main SHA: a lane worktree is a session's
        # working directory, not a branch owner. Attaching a branch here is
        # what makes two lanes fight over one ref.
        proc = _git(["worktree", "add", "--detach", str(path), sha], project.checkout)
        done.append(Check(f"worktree {path.name}", OK if proc.returncode == 0 else FAIL,
                          f"created detached at {sha[:12]} (origin/main)" if proc.returncode == 0
                          else _why(proc)))

    # A worktree that EXISTS but carries stale tracked config is invisible to
    # the loop above, which only ever creates missing ones.
    done.extend(advance_stale_worktrees(project, dry_run=dry_run, resolve=resolve))

    done.extend(apply_lane_tasks(project, dry_run=dry_run))
    done.extend(forge_onboard_identity.apply_identity(project, Check, dry_run=dry_run))
    done.extend(forge_onboard_identity.apply_global_helper(Check, dry_run=dry_run))

    source = platform_source()
    if source.resolve() != _THIS_CHECKOUT.resolve():
        done.append(Check("directive source", OK, f"linking from {source}"))
    sync = source / "sync_rules.py"
    if dry_run:
        done.append(Check("directives", OK, f"would run sync_rules.py --project {project.checkout}"))
    else:
        code, err = _run([sys.executable, str(sync), "--project", str(project.checkout)])
        done.append(Check("directives", OK if code == 0 else FAIL,
                          "synced" if code == 0 else err))
    # A plain session's hooks, in the repo's untracked settings (harmonic-forge#2218).
    if dry_run:
        done.append(Check("session hooks", OK, f"would run sync_pieces.py --project {project.checkout}"))
    else:
        code, err = _run([sys.executable, str(source / "tools" / "onboard" / "sync_pieces.py"),
                          "--project", str(project.checkout)])
        done.append(Check("session hooks", OK if code == 0 else FAIL,
                          "synced" if code == 0 else err))
    return done


def report(projects: list[Project], mode: str, dry_run: bool,
           manifest: Path | None = None) -> tuple[str, int]:
    lines: list[str] = []
    failed = 0
    for project in projects:
        checks = apply(project, dry_run) if mode == "apply" else verify(project, manifest)
        if mode == "apply":
            checks += verify(project, manifest)
        bad = sum(1 for c in checks if c.status == FAIL)
        failed += bad
        head = f"{project.name}" + (f"  ({project.repo})" if project.repo else "  (projected)")
        lines.append(f"\n== {head} — {'FAIL' if bad else 'green'}")
        lines += [f"  {c.line()}" for c in checks]
    lines.append(f"\n{len(projects)} project(s), {failed} failing check(s).")
    return "\n".join(lines), (1 if failed else 0)


def _emit(text: str, stream) -> None:
    """Write one line to `stream` so no encoding fault can escape (harmonic-forge#1683).

    Reduces the text once, by stream class, before any transport. A UTF-8
    stream (any alias, or a stream that declares no encoding, such as
    `io.StringIO`) gets the text with only its lone surrogates escaped. Any
    other or unknown codec gets the text reduced to ASCII with backslash
    escapes, so that codec only ever sees ASCII: this covers `utf-7`, which
    would otherwise encode a lone surrogate instead of escaping it
    (harmonic-forge#1798 finding 3). When that ASCII text does not survive a
    round trip through the stream's codec, every backslash in it is then
    doubled, the escapes the reduction added included: `raw_unicode_escape`
    reads a literal `\\u` as an escape, so it would reject the bytes (finding
    2) or decode an escaped lone surrogate back into the surrogate (#1798
    preclose pass 1). A codec that round-trips (ascii, latin-1, utf-7) keeps
    single backslashes.

    A stream without a `buffer` gets that text directly, never bytes decoded
    back through its own codec (finding 1). A stream with a `buffer` gets the
    text encoded with `backslashreplace` in its encoding, falling back to
    ASCII when that codec is unknown or rejects the handler (`idna`). A `None`
    stream (its fd closed at startup: `2>&-` or `>&-`) is skipped, as `print`
    skips it, so the caller's exit code stands.

    Accepted residual: a buffer-less stream whose writer rejects plain ASCII
    text (idna's 63-character label limit) raises `UnicodeError` out of
    `main()`; pinned by `test_bufferless_idna_writer_residual_is_pinned`.
    """
    if stream is None:
        return
    enc = getattr(stream, "encoding", None) or "utf-8"
    try:
        utf8 = codecs.lookup(enc).name == "utf-8"
    except LookupError:
        utf8 = False
    if utf8:
        text = text.encode("utf-8", "backslashreplace").decode("utf-8")
    else:
        text = text.encode("ascii", "backslashreplace").decode("ascii")
        try:
            data = text.encode(enc)
        except (LookupError, UnicodeError):
            round_trips = True  # unknown or rejecting codec: the buffered write falls back to ASCII
        else:
            try:
                round_trips = data.decode(enc) == text
            except UnicodeError:
                round_trips = False
        if not round_trips:
            text = text.replace("\\", "\\\\")
    buf = getattr(stream, "buffer", None)
    if buf is None:
        stream.write(text + "\n")
        return
    try:
        data = (text + "\n").encode(enc, "backslashreplace")
    except (LookupError, UnicodeError):
        data = (text + "\n").encode("ascii", "backslashreplace")
    stream.flush()
    buf.write(data)
    buf.flush()


def main(argv: list[str] | None = None) -> int:
    p = argparse.ArgumentParser(description="Onboard a repo to the 3-lane protocol.")
    p.add_argument("--project", help="Manifest `name` to act on (default: all).")
    p.add_argument("--apply", action="store_true",
                   help="Create what is missing. Without it the run only verifies.")
    p.add_argument("--dry-run", action="store_true",
                   help="With --apply or --install: print what would change, change nothing.")
    p.add_argument("--manifest", type=Path, default=None)
    p.add_argument("--install", action="store_true",
                   help="Link the lane launchers into ~/.local/bin and create the repo's "
                        "lane worktrees (harmonic-forge#1532).")
    p.add_argument("--repo", type=Path, default=None,
                   help="With --install: the repo whose lane worktrees to create (default: cwd).")
    p.add_argument("--force", action="store_true",
                   help="With --install: replace a launcher link that resolves elsewhere.")
    args = p.parse_args(argv)

    if args.install:
        if args.apply or args.project or args.manifest is not None:
            p.error("--install cannot be combined with --apply, --project or --manifest")
        import forge_onboard_install as foi
        try:
            # Repo and bin-dir resolution and the source probe are preflight, inside install().
            checks, code = foi.install(args.repo, force=args.force, dry_run=args.dry_run)
        except foi.InstallError as exc:
            _emit(f"forge-onboard: {exc}", sys.stderr)
            return 2
        # A Check can echo a non-UTF-8 path (a surrogate escape): _emit writes it escaped.
        _emit("\n".join(c.line() for c in checks), sys.stdout)
        return code
    if args.force or args.repo is not None:
        p.error("--force and --repo are valid only with --install")

    try:
        projects = load(args.manifest)
    except ManifestError as exc:
        print(f"forge-onboard: {exc}", file=sys.stderr)
        return 2

    if args.project:
        projects = [p for p in projects if p.name == args.project]
        if not projects:
            print(f"forge-onboard: no manifest entry named {args.project!r}",
                  file=sys.stderr)
            return 2

    text, code = report(projects, "apply" if args.apply else "verify", args.dry_run,
                        args.manifest)
    print(text)
    return code


if __name__ == "__main__":
    sys.exit(main())
