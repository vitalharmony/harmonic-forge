#!/usr/bin/env python3
"""Poll GitHub issue comments for a lane-post signal, one event per line
(harmonic-forge#442).

**Only Lane 1's posting tool (`l1_post.py` / `mise run l1-post`) stamps a
machine-readable marker** -- confirmed live against hrse#1530's real
comment history, 2026-09-03:

    <!-- l1-post v1; kind=handoff; posted-by=LANE-unset -->
    <!-- l1-post v1; kind=discussion; posted-by=LANE1 -->
    <!-- l1-post v1; kind=ready-for-l3; sha=...; body-sha256=...; checks=... -->

`l2_post.py`'s receipt-backed status comments and Lane 3's spec/gate
comments carry **no such marker** -- verified by grepping full comment
bodies, not assumed. They are plain markdown, distinguishable only by
their first heading line, which is NOT a fixed short code either (Lane 3's
real heading was `## Lane 3 Test Spec`, not `## L3S`). So detection here
is two different mechanisms depending on which lane posted:

- Lane 1 -> the `<!-- l1-post v1; kind=X -->` marker (reliable, exact).
- Lane 2 -> first line matches `^## L2[A-Z]` (`L2P`/`L2D`/`L2B` observed) or
  `^## L2 Finding` (harmonic-forge#571's `--kind finding` -- deliberately
  spelled with a space so it is never mistaken for an `L2P`/`L2D`/`L2B`
  status transition by this classifier or by HRSE2's `lane_state.py`, while
  still being visible to this belt as an `l2` event).
- Lane 3 -> first line matches `^## L3\\b` or `^## Lane 3\\b` (heuristic --
  no fixed vocabulary confirmed; widen this pattern if a real Lane 3
  heading is seen that doesn't match).

This is the correct signal for "did another lane just do something I need
to react to". Local git state (a shared worktree's `git log`) is NOT that
signal by itself -- a lane frequently works in a disposable per-issue
worktree (`~/Harmonic_Projects/.worktrees/hrse2-<N>-impl`) and never pushes until its counterpart
reviews, so a bare commit-watch can sit silent through a real completion
(this happened live on hrse#1530 -- the trigger for this script).

**But the worktree IS the right way to discover WHICH repo/issue to poll**
(operator's own design, corrected 2026-09-03 after a first draft required
manually plugging in `--repo`/`--issues` every session): a lane's current
branch names the issue it is on right now, so re-deriving `(repo, issue)`
from a worktree's live branch every poll cycle means the same command works
unmodified across every issue a lane ever picks up -- no manual input, and
it follows the lane automatically when it checks out a new branch.

Branch-name convention observed live across this repo's worktrees:
`l2/h1530-...`, `h1522/tier-group-rename`, `fix/1498-...`, `l2/f433-...`
(the `f` prefix means the branch's *subject issue* lives in
harmonic-forge, even though the worktree hosting it is a hrse checkout --
a real case, not hypothetical: a Tooling Exception can touch shared
`harmonic-forge/tools/` from an hrse-repo branch). A single run of 2-6
digits, optionally prefixed with one of `h`/`f`/`i` (hrse / harmonic-forge
/ cymagraph-infra), bounded by `/`, `-`, or the string's start/end, is
read as the issue number; the prefix letter picks the repo, and an
unprefixed number falls back to the worktree's own `git remote` repo.
Branches with no such run (`docs/some-name`) are silently skipped.

Designed to be pasted as a `Monitor` tool `command` verbatim, or run
standalone from a terminal. Prints ONE line per new comment whose detected
`lane` (`l1`/`l2`/`l3`) is in `--watch`; every other comment (plain chat,
a lane not being watched) is silent.

**`--queue-for <lane>` no longer searches (harmonic-forge#686).** It used to
answer "which issue is currently queued to me, repo-wide, without anyone
naming a number" via an account-wide `gh api search/issues` call, once per
repo per `QUEUE_KINDS[lane]` kind, every poll cycle. That is exactly the
independent, issue-number-free discovery the operator's own ruling forbids
(harmonic-forge#640, restated 2026-09-18: *"You NEVER scan the repo EVER
looking for work"*) -- so it is gone, for every lane, not narrowed. What
`--queue-for` does now: it takes the candidate set the belt already holds
(worktree-resolved `(repo, issue)` pairs from `--all-worktrees`, any
explicit `--repo`/`--issues`, and any `(repo, issue)` `read_queue_candidates`
finds recently recorded -- see below) and, for each, re-checks the full
comment history to decide whether an `l1-post` marker of an eligible
`QUEUE_KINDS[lane]` kind is still the LATEST classified comment -- once
anything is posted after it, the issue drops out of the queue on its own,
with no separate "I'm done" bookkeeping anywhere. That per-issue re-check
is unchanged from before; only the part that used to invent the candidate
set is gone.

**Every lane's no-worktree inbound is covered by a fourth candidate source,
not lost -- Lane 3 included (harmonic-forge#691, rescoped).** A Lane 2
handoff, a Lane 1 Plan-First `plan`, and a Lane 3 `ready-for-l3`/`ae`/
`sweep`/`ae-and-sweep` are each posted on an issue that, by construction,
may have no worktree yet -- which is the exact gap harmonic-forge#596 and
#618 already fixed once, and which removing the account-wide search
without a replacement would have reopened. The replacement is not a scan:
`l1_post.py` (HRSE2), `l2_post.py` (this repo), and
`post_lane_discussion.py` (HRSE2, for the `plan` Lane 2 writes by hand and
Lane 3's `spec`/`gate-result`) are the only three places any `l1-post v1`
marker is ever written, so all three call the shared `belt_candidates.py`
module's `record_candidate(repo, issue, kind, posted_by)` on every
successful post, and `read_queue_candidates` (a thin wrapper over
`belt_candidates.read_candidates`, below) reads it -- no GitHub call, and a
candidate exists only because a session already handed it a number by
posting on it.

**Lane 1 has a fifth: recorded R-0352 deferrals (harmonic-forge#1564).** An
issue filed with a `blocked-on-prerequisite` or `deferred-design-record`
exception has no worktree and no candidate entry, and the operator's comment
that releases it (`go`) carries no marker. `gh_issue.py` (and the backfill
CLI `record_deferral.py`) records the deferral in
`deferral_store.py`'s `deferrals/` store (core), `queue_cycle` adds every recorded
deferral to Lane 1's candidate set (`read_deferrals`, no GitHub call), and
`discover_queue` queues `queued-for-l1 kind=deferral-trigger owes=handoff`
for a later unclassified comment whose first non-blank raw line is `go`, optionally
followed by one group or issue token (`RELEASE_RE`), posted by the entry's recorded
`operator_login`. Only a post stamped `posted-by=LANE1` (a `lane-comment`
from a `LANE=1` session) clears it; a handoff discharges it, at the writer
(`l1_post.py`) and, as the backfill fallback, on the thread
(`_deferral_trigger`). Every store touch is Lane 1's only.

**Kind- and poster-filtered, not just repo and age (harmonic-forge#691
AC2').** The pre-rescope design recorded only `{repo, issue, posted_at}`,
so every issue ANY writer had ever touched in 14 days stayed a candidate
for EVERY lane -- measured at up to ~200 REST calls/tick against this
script's own ~17.6/tick baseline (`discover_queue` re-checks each
candidate's full comment history live). Recording `kind` and `posted_by`
lets `read_queue_candidates` pre-filter to what `discover_queue` would
accept anyway (`kind` in `QUEUE_KINDS[lane]`, `posted_by` in
`QUEUE_POSTERS[lane]`) before spending a single REST call, which is what
brings Lane 3's coverage in at the same near-zero cost as Lane 1's and
Lane 2's, rather than reopening the over-broad candidate set the kind-less
version risked. An earlier revision of this note called Lane 3's gap an
accepted design call; it was not structural, only that the pre-rescope
recorder didn't carry enough to tell Lane 3's inbound apart from Lane 2's
on the same file -- see "Role: Lane 3" in DESIGN.md.

Usage
-----
    # One command per lane per workspace (harmonic-forge#917), in
    # CANONICAL_BELTS order. `--workspace` restricts --all-worktrees and
    # --account-repos to that workspace's projects.toml projects, so the vh,
    # leasepal and kenekted sessions never queue the same issue.
    # tools/lane/belt_plan.py prints the one for the session's checkout.

    # The Lane 1 case: every live worktree, repo-wide, plus --queue-for l1
    # re-checking any issue a worktree, --issues, or a recent l2_post.py
    # `plan` posting already names:
    python3 watch_lane_posts.py --all-worktrees --account-repos vitalharmony,harmonicarchitect \\
        --queue-for l1 --watch l2 --watch l3 --interval 300 --deadline-seconds 1800 --workspace kenekted
    python3 watch_lane_posts.py --all-worktrees --account-repos vitalharmony,harmonicarchitect \\
        --queue-for l1 --watch l2 --watch l3 --interval 300 --deadline-seconds 1800 --workspace leasepal
    python3 watch_lane_posts.py --all-worktrees --account-repos vitalharmony,harmonicarchitect \\
        --queue-for l1 --watch l2 --watch l3 --interval 300 --deadline-seconds 1800 --workspace vh

    # The Lane 2 case: both halves, same candidate-supplied contract.
    # --all-worktrees follows Lane 2 into its per-issue
    # ~/Harmonic_Projects/.worktrees/<repo>-<issue>-impl checkout; --queue-for l2 re-checks whichever
    # of those (plus any --issues, plus a recent l1_post.py `handoff`/
    # `rework` posting) carry an eligible marker:
    python3 watch_lane_posts.py --all-worktrees --account-repos vitalharmony,harmonicarchitect \\
        --queue-for l2 --watch l1 --interval 300 --deadline-seconds 1800 --workspace kenekted
    python3 watch_lane_posts.py --all-worktrees --account-repos vitalharmony,harmonicarchitect \\
        --queue-for l2 --watch l1 --interval 300 --deadline-seconds 1800 --workspace leasepal
    python3 watch_lane_posts.py --all-worktrees --account-repos vitalharmony,harmonicarchitect \\
        --queue-for l2 --watch l1 --interval 300 --deadline-seconds 1800 --workspace vh

    # The Lane 3 case: Lane 3 has no worktree of its own, so its candidate
    # set is whatever --repo/--issues names explicitly, plus (harmonic-forge#691
    # AC7') any recent l1_post.py ready-for-l3/ae/sweep/ae-and-sweep posting --
    # an empty set yields an empty queue, not a scan. The repo set for
    # --all-worktrees/--account-repos is still DERIVED, not listed (R-0122):
    python3 watch_lane_posts.py --queue-for l3 --account-repos vitalharmony,harmonicarchitect \\
        --watch l1 --interval 300 --deadline-seconds 1800 --workspace kenekted
    python3 watch_lane_posts.py --queue-for l3 --account-repos vitalharmony,harmonicarchitect \\
        --watch l1 --interval 300 --deadline-seconds 1800 --workspace leasepal
    python3 watch_lane_posts.py --queue-for l3 --account-repos vitalharmony,harmonicarchitect \\
        --watch l1 --interval 300 --deadline-seconds 1800 --workspace vh

    # No lane arms the retired account-wide belt sweep
    # (harmonic-forge#640/#659); the flag no longer exists.

**There is no manual-override / one-shot form any more (harmonic-forge#651
AC1, pitch-inspection override).** Every invocation -- Bash, Monitor,
`subprocess`, cron, a hand-typed debugging command -- reaches this same
`main()`, and `main()` has no branch that exits before its `while True:`
loop. So every invocation is belt mode, and every invocation is checked
against `CANONICAL_BELTS[os.environ["LANE"]]` and refused verbatim
(printing the exact command to copy) if it does not match. A static
`--repo OWNER/REPO --issues N --watch ...` debugging command that predates
this issue is no longer runnable this way -- there is no flag combination
exempt from the LANE/canonical-argv gate. Every lane has one table
entry per workspace, its belt (harmonic-forge#917); Lane 3's former
repo-wide sweep is the retired account-wide belt sweep (harmonic-forge#659)
and no longer in the table.

The exact tool calls a lane makes to arm (this Monitor command, plus the
`/loop` suspenders) are printed by `tools/lane/belt_plan.py`, and a
PreToolUse hook (`tools/hooks/enforce_belt_arming.py`) denies any other
arming call (harmonic-forge#659).

**Line-kind filter (harmonic-forge#1713 AC2/AC3).** For Lanes 2 and 3 a
`left-queue-for-<lane>` line streams only while the session's task list holds
an open entry for the issue (or the issue was offered within the re-offer
window), and a branch-ahead line only while an open entry for it names another
lane as owner (or is `in_progress`); otherwise both go to stderr. An unreadable
task list streams the line, and every other line kind is never filtered. A
branch-ahead notice routed to stderr is not recorded as announced, and each
belt keeps its own notice store, seeded once from the per-lane one.

`--queue-for`, `--worktrees`/`--all-worktrees`, and `--repo`/`--issues` may
be combined; the watched set is their union, re-derived every cycle. The one
rejected combination is `--issues` with more than one repo -- an issue number
means nothing without exactly one repo to resolve it against. Exits only on
error or Ctrl-C; runs until stopped otherwise.

**What each belt prints (harmonic-forge#851).** The comment-watch prints a
comment only when the belt's own `--queue-for` lane owes its kind
(`KIND_OWNER`), or the kind is unowned (`discussion`, or any kind the table
does not know). So Lane 2 no longer hears the Lane 1 <-> Lane 3 channel.
Every queued line names its obligation:
`<repo>#<n> queued-for-<lane> kind=<k> owes=<action>`, from `OWES`.
`SKILL.md` rule 9 is the matching action table. Lane 2 takes work only from
Lane 1 (harmonic-forge#1099, R-0207): no gate result reaches Lane 2 on either
channel. A non-PASS, non-BLOCKED gate result queues to Lane 1 from any poster,
as `kind=gate-result owes=fail-review` (`owes=sticky-wicket` when that is
owed), and Lane 1's `rework` is what queues the fix to Lane 2.

DO NOT paste a `--worktrees <static path>` command for a lane's belt. A
hardcoded worktree list goes stale the moment an ephemeral checkout appears
(harmonic-forge#590), and for Lane 2 the shared checkout it would name is the
one path Lane 2 is forbidden to work in.
"""
from __future__ import annotations

import argparse
import datetime as dt
import fcntl
import json
import os
import re
import signal
import stat as _stat
import subprocess
import sys
import time
from time import monotonic as _monotonic
from pathlib import Path
from typing import Any, Callable, Iterable

sys.path.insert(0, str(Path(__file__).parent))

sys.path.insert(0, str(Path(__file__).resolve().parent.parent / "onboard"))
import manifest as onboard_manifest  # noqa: E402
from manifest_identity import workspace_for  # noqa: E402
from manifest_identity import workspaces as manifest_workspaces  # noqa: E402

import belt_batch_view  # noqa: E402
import _etag_cache  # noqa: E402  (harmonic-forge#1393: conditional issue and thread reads)
import release_milestone  # noqa: E402  (harmonic-forge#1382 C1: the one current-release definition)
import belt_candidates  # noqa: E402
import deferral_store  # noqa: E402  (harmonic-forge#1564: core, so filing never imports the belt)
from retired_artifacts import RETIRED_ARTIFACTS  # noqa: E402
#: harmonic-forge#851: the FAIL/PASS reader for a gate result is
#: `lane_state.py`'s, imported rather than restated -- a second regex is how
#: two readers of one heading drift apart.
import gate_ci  # noqa: E402
import markdown_strip  # noqa: E402
import footer_digest  # noqa: E402
import staleness_ff  # noqa: E402
# harmonic-forge#1221: another lane's post on a held issue owes this session's
# task-list entry an update. Never raises; an import failure leaves the watch as
# it was.
sys.path.insert(0, str(Path(__file__).resolve().parent.parent / "hooks"))
try:
    import tasklist_owed as _tasklist_owed  # noqa: E402
except Exception as _exc:  # noqa: BLE001 -- AC6: a broken module must not stop the belt
    print(f"[watch_lane_posts] task-list markers off: tasklist_owed did not import: {_exc}",
          file=sys.stderr)
    _tasklist_owed = None

# harmonic-forge#1398: the watcher writes the belt heartbeat once per poll; a
# suspenders tick reads its age. Never raises: a broken module must not stop the
# belt, and a belt that cannot write its heartbeat reads as stale, which is the
# direction that lets a tick re-arm it.
sys.path.insert(0, str(Path(__file__).resolve().parent.parent / "lane"))
try:
    import belt_heartbeat as _belt_heartbeat  # noqa: E402
except Exception as _exc:  # noqa: BLE001
    print(f"[watch_lane_posts] heartbeat off: belt_heartbeat did not import: {_exc}",
          file=sys.stderr)
    _belt_heartbeat = None
try:
    import afk_toggle as _afk_toggle  # noqa: E402  (harmonic-forge#1398: the afk cutoff)
except Exception as _exc:  # noqa: BLE001
    print(f"[watch_lane_posts] afk cutoff off: afk_toggle did not import: {_exc}",
          file=sys.stderr)
    _afk_toggle = None

from belt_mechanics import (  # noqa: E402
    CallCounter,
    GhAsError,
    IdentityMismatch,
    OfferState,
    SeenSet,
    TickLog,
    Watermarks,
    assert_identity,
    gh_as,
    query_since,
)

#: harmonic-forge#518 AC4. Every GitHub call in this file routes through
#: `gh-as <account>`, never bare `gh`. Bare `gh` resolves against whatever the
#: global config points at, so a `vitalharmony`-scoped session polling a
#: `harmonicarchitect` repo 404s or returns empty — and an empty monitor result
#: is indistinguishable from "no new work." Silence is the one signal this
#: protocol cannot interpret, so the account is explicit.
#:
#: Module-level because the call sites are leaf helpers reached from several
#: paths; threading it through every signature would be a larger diff than the
#: change warrants and would not make it more explicit.
_ACCOUNT = "vitalharmony"

_REPO_ACCOUNTS: dict[str, str] | None = None


def _account_of(repo: str) -> str:
    """The account whose slot reaches `repo`, from `projects.toml`; the process default otherwise.

    harmonic-forge#820: one belt now covers repos on more than one account (vitalharmony AND
    harmonicarchitect), so each call is scoped to ITS repo's account, not to one process-wide
    value. A vitalharmony query against a harmonicarchitect repo reads EMPTY, and an empty poll
    reads as "no new work".
    """
    global _REPO_ACCOUNTS
    if _REPO_ACCOUNTS is None:
        try:
            _REPO_ACCOUNTS = {p.repo.lower(): p.account for p in onboard_manifest.load()
                              if p.repo and p.account}
        except Exception:  # noqa: BLE001 -- unreadable manifest: fall back to the default
            _REPO_ACCOUNTS = {}
    return _REPO_ACCOUNTS.get((repo or "").lower()) or _ACCOUNT


#: harmonic-forge#1489: the release entry in `active_milestones`. It names no
#: milestone: it resolves to the repo's open milestone with the lowest
#: version-shaped title (3.10 after 3.9, 3.2.1 before 3.3), so a release needs no
#: manifest edit. Literal titles (`Platform`) are kept as written.
#: harmonic-forge#1382 C1: resolved by `release_milestone.current_release`, the
#: definition R-0404 and the filing gate use, so the three never disagree.
CURRENT_RELEASE = "@current-release"
#: repo -> the resolved release title (None: no open X.Y milestone), or the
#: `_RELEASE_READ_FAILED` marker. Failures are kept too (named change N2), so an
#: outage costs one read per tick, not one per candidate. Cleared at each tick's
#: start and end; outside the tick loop it lives for the process, so a one-shot
#: invocation makes at most one read (N1).
_RELEASE_READ_FAILED = object()
_TICK_RELEASE: dict[str, object] = {}


def _current_release(repo: str) -> object:
    """The repo's current release title, None when no `X.Y` milestone is open,
    or `_RELEASE_READ_FAILED`. One counted milestones read per repo per tick."""
    key = (repo or "").lower()  # one read per repo whatever its spelling (pass 1)
    if key in _TICK_RELEASE:
        return _TICK_RELEASE[key]
    result: object = _RELEASE_READ_FAILED
    try:
        resp = _etag_cache.conditional_get(_account_of(repo), f"repos/{repo}/milestones?state=open&per_page=100",
                                           _COUNTER)
        if resp.status in (200, 304) and resp.body:
            body = json.loads(resp.body)
            if isinstance(body, list):  # any other shape is a failed read (pass 1)
                titles = [str(m.get("title") or "") for m in body if isinstance(m, dict)]
                result = release_milestone.current_release(titles)
    except Exception as exc:  # noqa: BLE001 -- reported; the caller fails closed
        print(f"[watch_lane_posts] {repo} milestones unreadable: {exc}", file=sys.stderr)
    if result is _RELEASE_READ_FAILED:
        print(f"[watch_lane_posts] {repo}: {CURRENT_RELEASE} unresolved (milestones read failed), "
              "holding milestoned candidates", file=sys.stderr)
    elif result is None:
        print(f"[watch_lane_posts] {repo}: {CURRENT_RELEASE} resolves to nothing (no open X.Y milestone)",
              file=sys.stderr)
    _TICK_RELEASE[key] = result
    return result


def _active_milestones(repo: str) -> frozenset[str] | None:
    """The operator's live releases for `repo` from `projects.toml`
    (harmonic-forge#952); empty means no milestone filtering. Read on every
    call, never cached: the list changes with each release, and a belt runs
    for hours (preclose finding: a process-lifetime cache kept skipping a
    newly listed milestone). None when the manifest cannot be read: the caller
    then holds back every milestoned candidate for that tick (preclose pass 2:
    reading "no filtering" there dispatched out-of-release work for one tick).
    `@current-release` (harmonic-forge#1489) resolves through
    `_current_release`; a failed resolution is None, the same fail-closed path."""
    try:
        for project in onboard_manifest.load():
            if project.repo and project.repo.lower() == (repo or "").lower():
                titles = set(project.active_milestones)
                if CURRENT_RELEASE in titles:
                    titles.discard(CURRENT_RELEASE)
                    release = _current_release(repo)
                    if release is _RELEASE_READ_FAILED:
                        return None
                    if release is not None:
                        titles.add(str(release))
                    elif not titles:
                        # Nothing resolved and no literal left: an empty set would read
                        # as "no filtering" at discover_queue, so hold instead (pass 1).
                        return None
                return frozenset(titles)
    except Exception as exc:  # noqa: BLE001 -- reported; the caller fails closed
        print(f"[watch_lane_posts] projects.toml unreadable, holding milestoned candidates: {exc}",
              file=sys.stderr)
        return None
    return frozenset()
_COUNTER = CallCounter()

#: harmonic-forge#958 AC5: one `issues/{n}` read and one full-thread read per
#: issue per tick, whichever readers ask. Cleared at the start of every tick
#: (`_reset_tick_reads`), so nothing is served across ticks. Only successful
#: reads are kept: a failure is re-attempted by the next caller exactly as
#: before, so the error semantics (AC6) are unchanged.
_TICK_META: dict[tuple[str, int], tuple[str | None, set[str] | None, str | None]] = {}
_TICK_THREADS: dict[tuple[str, int], list[dict]] = {}
#: harmonic-forge#1830 AC4 (pass 1 survivor 1): the issues whose short read was
#: already reported this tick. Two readers (the queue and the comment watch) can
#: each reach the same short thread in one tick; the read is still retried by
#: each, but the stderr note is printed once.
_TICK_SHORT_NOTED: set[tuple[str, int]] = set()
#: harmonic-forge#1831: consecutive ticks each issue's thread read was held short,
#: and the issues whose current hold episode already printed its stdout line. A
#: complete read of the issue's thread ends the episode (pops both). Deliberately
#: NOT cleared by `_reset_tick_reads`/`_end_tick_reads`: they count across ticks.
_SHORT_STREAK: dict[tuple[str, int], int] = {}
_SHORT_ANNOUNCED: set[tuple[str, int]] = set()
_SHORT_STREAK_N = 3
#: harmonic-forge#1831 reforge: where this belt persists `_SHORT_ANNOUNCED`, so a belt
#: restart (a deploy's exit 75, the fallback Monitor's 1800 s re-arm) neither repeats
#: nor loses an episode's line. `_main` sets it to `_BELT_STATE/held-<belt_id>.json`;
#: None (a test, a caller outside a belt) keeps the set in memory only, as before.
#: The streak is never persisted.
_SHORT_ANNOUNCED_PATH: Path | None = None
#: Off until the tick loop starts a tick: a caller outside the loop (a test,
#: another module) never gets a cached read.
_TICK_READS_ON = False


def _reset_tick_reads() -> None:
    global _TICK_READS_ON
    _TICK_META.clear()
    _TICK_THREADS.clear()
    _TICK_RELEASE.clear()
    _TICK_SHORT_NOTED.clear()
    _TICK_READS_ON = True


def _end_tick_reads() -> None:
    global _TICK_READS_ON
    _TICK_READS_ON = False
    _TICK_META.clear()
    _TICK_THREADS.clear()
    _TICK_RELEASE.clear()
    _TICK_SHORT_NOTED.clear()


def _load_held_announced(path: Path) -> None:
    """harmonic-forge#1831 reforge: make `path` this belt's announced-hold store and load
    it into `_SHORT_ANNOUNCED`. A missing file loads empty; an unreadable or corrupt one
    loads empty with one stderr note. Empty fails toward announcing: at most one repeated
    line, never a lost one. Never raises."""
    global _SHORT_ANNOUNCED_PATH
    _SHORT_ANNOUNCED_PATH = path
    _SHORT_ANNOUNCED.clear()
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except FileNotFoundError:
        return
    except Exception as exc:  # noqa: BLE001 - a bad store must not stop the belt
        print(f"[watch_lane_posts] held-thread store {path} unreadable ({exc}); loading it "
              "empty, so a held thread may be announced again", file=sys.stderr)
        return
    if not isinstance(data, list):
        print(f"[watch_lane_posts] held-thread store {path} is not a list; loading it "
              "empty, so a held thread may be announced again", file=sys.stderr)
        return
    for key in data:
        repo, sep, issue = str(key).rpartition("#")
        if sep and repo and issue.isdigit():
            _SHORT_ANNOUNCED.add((repo, int(issue)))


def _save_held_announced() -> bool:
    """Write `_SHORT_ANNOUNCED` to this belt's store atomically (temp file plus
    `os.replace`, as `_save_notices` does). True when written or when there is no store
    (in memory only). Never raises: the caller prints its line before this runs."""
    path = _SHORT_ANNOUNCED_PATH
    if path is None:
        return True
    try:
        path.parent.mkdir(parents=True, exist_ok=True)
        tmp = path.with_name(f"{path.name}.{os.getpid()}.tmp")
        tmp.write_text(json.dumps(sorted(f"{r}#{n}" for r, n in _SHORT_ANNOUNCED)),
                       encoding="utf-8")
        os.replace(tmp, path)
        return True
    except Exception as exc:  # noqa: BLE001 - the belt must outlive a bad state dir
        print(f"[watch_lane_posts] held-thread store {path} not written ({exc}); a restarted "
              "belt may announce this hold again", file=sys.stderr)
        return False


#: The full marker text, not just its `kind=` field (harmonic-forge#583) --
#: `posted-by` has to be extracted from the SAME matched span, the same way
#: `fetch_lane1_context.py`'s `is_lane1_comment` already scopes its field
#: regexes to one matched marker rather than `.search()`-ing the whole body
#: (harmonic-forge#269): scoping only the kind lookup and leaving
#: `posted-by` unscoped would reopen exactly that hole one field over.
_MARKER_RE = re.compile(r"<!--\s*l1-post\s+v\d+;.*?-->", re.DOTALL)
_KIND_RE = re.compile(r"kind=([\w-]+)")
_POSTED_BY_RE = re.compile(r"posted-by=([\w-]+)")
_PLAN_FIRST_RE = re.compile(r"plan-first=(\w+)")
#: harmonic-forge#583 AC1/AC2. `l2_post.py` now stamps this same marker on
#: every kind it posts -- so the marker's mere presence no longer implies
#: Lane 1 the way it safely could before. `posted-by`, when present, says
#: which lane actually posted; ABSENT is the backward-compatibility case
#: (every marker minted before this landed, Lane 1's entire historical
#: corpus, carries no `posted-by` at all) and an unrecognized value both
#: default to `l1` -- do not raise or treat either as unclassifiable, that
#: default IS the contract that keeps the pre-#583 corpus reading the same.
_POSTED_BY_LANE = {"LANE2": "l2", "LANE3": "l3"}
#: `L2[A-Z]` catches the status-transition headings (`L2S`/`L2D`/`L2B`).
#: `L2 Finding` (harmonic-forge#571) is a distinct alternative, not a widened
#: character class, precisely so it stays visible to this belt without ever
#: being confused for a status transition by anything reading `L2[A-Z]`.
#: Still matches a legacy `## L2P` comment from before the harmonic-forge#583
#: rename (AC8) -- `L2[A-Z]` never depended on which letter, and no
#: historical body is rewritten.
_L2_HEADING_RE = re.compile(r"^##\s+(?:L2[A-Z]\b|L2 Finding\b)")
_L3_HEADING_RE = re.compile(r"^##\s+(L3\b|Lane 3\b)")
#: The `L2 Finding` heading specifically, as opposed to a real `L2[A-Z]`
#: status transition -- both are matched by `_L2_HEADING_RE` above (a
#: finding must be visible to `_classify` at all, harmonic-forge#571 AC4),
#: but `discover_queue`'s "last classified comment wins" walk (harmonic-
#: forge#580 AC1) must not let a finding overwrite queue membership the way
#: a real status transition does: a finding is a defect report, not a lane
#: handoff, and posting one must never silently drop an issue out of
#: whichever lane's queue it already sat in.
_L2_FINDING_RE = re.compile(r"^##\s+L2 Finding\b")
#: The `## L2D` heading, for the same markerless-fallback reason as
#: `_L2_FINDING_RE` above -- harmonic-forge#583 AC4's belt-completion signal
#: needs to recognize a completion whether it classified via the marker
#: (`detail == "completion"`) or, for a comment posted before #583 landed,
#: via this heading fallback.
_L2_COMPLETION_RE = re.compile(r"^##\s+L2D\b")


def _is_l2_finding(lane: str, detail: str) -> bool:
    """True when a `_classify` result represents an `l2` `finding` --
    either the harmonic-forge#583 marker path (`detail == "finding"`) or the
    pre-#583 / markerless heading-fallback path (`detail` is the literal
    `## L2 Finding ...` headline). Both must be recognized: `l2_post.py`
    stamps a marker on every kind now (#583 AC1), so a finding posted today
    classifies via the marker branch, while the historical corpus and any
    hand-typed post still fall back to the heading (AC5)."""
    return lane == "l2" and (detail == "finding" or _L2_FINDING_RE.match(detail) is not None)


#: harmonic-forge#1891: the Lane 2 status kinds Lane 1's queue carries.
_L2_STATUS_KINDS = ("completion", "blocked")


def _ends_l2_status(poster: str, kind: str, body: str) -> bool:
    """harmonic-forge#1891 preclose pass 1 survivor 1: does a comment after a
    queued Lane 2 `completion` or `blocked` end it on Lane 1's queue? Yes for
    a Lane 1 post (stamped `posted-by=LANE1`, or any non-`discussion` kind
    `_classify` reads as `l1`, such as an unlaned `ready-for-l3`) and for a
    newer Lane 1 queue item, which replaces it. No for a `discussion` from
    Lane 2, Lane 3 or an unlaned session: the completion is still owed."""
    if _stamped_lane1(body) or (poster == "l1" and kind != "discussion"):
        return True
    if _is_gate_report(kind, body):
        return True
    return kind in QUEUE_KINDS["l1"] and (
        poster in QUEUE_POSTERS["l1"] or kind in QUEUE_ANY_POSTER_KINDS["l1"])


def _is_l2_completion(lane: str, detail: str) -> bool:
    """The `completion`-kind analogue of `_is_l2_finding` above, for
    harmonic-forge#583 AC4's branch-ahead-without-completion check."""
    return lane == "l2" and (detail == "completion" or _L2_COMPLETION_RE.match(detail) is not None)

#: A run of 2-6 digits, optionally prefixed with one repo-selecting letter,
#: bounded by `/`, `-`, or the string's start/end -- e.g. `h1530` in
#: `l2/h1530-null-tolerant-sync-predicate`, `1498` in `fix/1498-...`,
#: `f433` in `l2/f433-drift-check-patch-id`. `re.search`, not `match` --
#: the run can sit anywhere in the branch name.
#: Prefix letter -> repo, and the regex class built from it, both DERIVED from
#: `projects.toml` (harmonic-forge#605 preclose finding). Three hardcoded copies
#: of this map existed and onboarding openclaw exposed them: `O` was added to the
#: manifest and to `lane-shorthand.md`, and the belt still resolved nothing for a
#: branch like `l2/o12-fix` because this class read `[hHfFiI]`. A prefix table
#: that must be edited in four places to add a repo is the drift the manifest
#: exists to end -- so it is read, not restated.
_PREFIX_REPO = onboard_manifest.prefix_repos()

_BRANCH_ISSUE_RE = re.compile(
    r"(?:^|/)(?P<prefix>[" + "".join(sorted(
        {c for k in _PREFIX_REPO for c in (k.lower(), k.upper())})) +
    r"])?(?P<num>\d{2,6})(?=[-/]|$)")

_REMOTE_REPO_RE = re.compile(r"github\.com[:/](?P<repo>[\w.-]+/[\w.-]+?)(?:\.git)?$")

#: `l1-post` kinds that hand each lane something to do. `l2`'s kinds are
#: `handoff` and `rework`, deliberately NOT `discussion` -- R-0337
#: (`harmonic-forge/rules/lane-shorthand.md`) measured every thread on
#: `vitalharmony/hrse` and found 63 issues whose newest marker after
#: `l2.done` was a `discussion`, and *none* of them was a request for more
#: work (closing notes, merge confirmations, gate sign-offs). A Lane 1
#: request for more work on an existing branch is posted `--kind rework`
#: specifically so it is distinguishable from that noise. `discussion` was
#: here until harmonic-forge#570's preclose review measured it live against
#: this repo (36 of 46 `--queue-for l2` hits were `discussion`, none
#: actionable) and it was removed.
QUEUE_KINDS = {
    "l3": ("ready-for-l3", "ae", "sweep", "ae-and-sweep"),
    # harmonic-forge#1099: Lane 2 takes work only from Lane 1. A gate result
    # is never Lane 2's trigger; Lane 1 reviews a FAIL and posts a `rework`.
    "l2": ("handoff", "rework"),
    # harmonic-forge#618. Lane 1's belt is worktrees-first (#590), and a
    # Plan-First issue HAS NO WORKTREE until Lane 1 approves the plan -- the
    # branch is created in response to the approval. So the single most
    # time-sensitive thing Lane 1 owes was structurally invisible to it: four
    # plans (hrse#1383/#1662/#1663/#1771) sat unactioned until Lane 2 asked why
    # they were being ignored.
    #
    # This is the third instance of one property: A LANE'S INBOUND WORK HAS NO
    # WORKTREE, because the worktree is created in response to it. Lane 2's
    # handoff (#596), Lane 1's plan (here). Lane 3 never showed the symptom
    # because its inbound was queue-discovered from the start.
    #
    # `plan` ONLY, deliberately. Not `discussion` -- that was removed from
    # `l2`'s kinds on a measurement of 63 issues whose newest marker was a
    # discussion, none actionable, and adding it here would reintroduce that
    # noise on the lane with the least capacity to absorb it. The four stalled
    # plans were posted as `discussion`; harmonic-forge#618's guard in
    # `post_lane_discussion.py` is what makes `plan` the marker they carry.
    #
    # harmonic-forge#1099: `gate-result` too, from any poster
    # (`QUEUE_ANY_POSTER_KINDS`), and only a non-PASS, non-BLOCKED one.
    #
    # harmonic-forge#1891: Lane 2's `completion` and `blocked` too. Their only
    # channel was a one-shot comment-watch line, so one printed where no
    # session read it (hrse#2915: a dying window's last poll; hrse#1810: a
    # re-scoped belt) was never offered again. As queue kinds they are
    # re-offered by `OfferState` and retracted by Lane 1's next post.
    "l1": ("plan", "spec", "gate-result", "completion", "blocked"),
}

#: WHO must have posted the marker for it to queue work TO a lane.
#:
#: harmonic-forge#618. This was hardcoded as `last_kind[0] == "l1"`, which is
#: correct for Lane 2 and Lane 3 -- Lane 1 hands work down -- and structurally
#: wrong for Lane 1, whose inbound is handed UP by Lane 2. Adding
#: `QUEUE_KINDS["l1"]` alone changed nothing: a `kind=plan` marker is
#: `posted-by=LANE2`, so the hardcoded check rejected it and the queue stayed
#: empty. Caught by running it rather than by reading it.
#:
#: Lane 1 accepts from l2 and l3 but never from itself -- "already acted" is
#: still expressed by Lane 1's own marker being newest.
QUEUE_POSTERS: dict[str, tuple[str, ...]] = {
    "l3": ("l1",),
    "l2": ("l1",),
    "l1": ("l2", "l3"),
}

#: harmonic-forge#851. Kinds that queue to a lane WHOEVER posted them -- a
#: per-kind exception that never widens `QUEUE_POSTERS` for the lane's other
#: kinds. A gate result is stamped `posted-by=LANE1` or `LANE-unset` when it is
#: posted outside a `LANE=3` session (`post_lane_discussion.py`), and Lane 1
#: owes the FAIL review no matter which of those it says (harmonic-forge#1099;
#: this was Lane 2's exception under #851). `kind=` is stamped
#: only after the posting tool validated the body, so it is the authority.
QUEUE_ANY_POSTER_KINDS: dict[str, tuple[str, ...]] = {
    "l1": ("gate-result",),
}

#: harmonic-forge#851 Part 1. Which lane OWES the next action on each marker
#: kind. `comment_watch_cycle` emits a comment to a belt only when that belt's
#: own `--queue-for` lane owns its kind, or the kind is unowned. The poster is
#: never consulted: `posted-by` is not authoritative (an unlaned session stamps
#: `LANE-unset`), and a filter keyed on who posted is the defect this fixes --
#: Lane 2's `--watch l1` belt relayed every Lane 3 channel event.
#:
#: `discussion` is unowned: a Plan-First ratification is posted as a Lane 1
#: discussion, and Lane 2 must hear it. A kind ABSENT from this table is
#: unowned too, so every belt emits it -- a kind added later (as `finding` and
#: `rework` both were) shows up as recoverable noise rather than vanishing
#: silently from the belt that owes it.
KIND_OWNER: dict[str, str | None] = {
    "handoff": "l2",
    "rework": "l2",
    "ready-for-l3": "l3",
    "ae": "l3",
    "sweep": "l3",
    "ae-and-sweep": "l3",
    "plan": "l1",
    "spec": "l1",
    "gate-result": "l1",
    "completion": "l1",
    "blocked": "l1",
    "finding": "l1",
    # harmonic-forge#1036: a carried-forward PASS is Lane 1's own record; it
    # queues nothing (absent from QUEUE_KINDS) and stays off the L2/L3 belts.
    "carry-forward": "l1",
    # harmonic-forge#1694: the operator's Retest ruling as Lane 1 records it
    # (R-0222). Lane 1's own record, like carry-forward: it queues nothing and
    # stays off the L2/L3 belts (Lane 2 never acts on a gate result).
    "retest": "l1",
    "discussion": None,
}

#: harmonic-forge#851 Part 2. The obligation a `queued-for-<lane>` line names,
#: rendered as its ` owes=<action>` suffix. `skills/belt-and-suspenders/SKILL.md`
#: rule 9 carries the matching table (one row per lane and value), and
#: `test_belt_skill_matches_table.py` fails when the two diverge. A Lane 2
#: `handoff` is the one row that depends on the marker: `plan` when its footer
#: says `plan-first=true` or carries no `plan-first` field (fail-safe),
#: otherwise `implement` -- see `_queue_owes`.
OWES: dict[str, dict[str, str]] = {
    "l3": {"ready-for-l3": "spec", "sweep": "gate", "ae-and-sweep": "gate",
           "ae": "sweep-missing"},
    "l2": {"handoff": "implement", "rework": "fix"},
    "l1": {"plan": "plan-review", "spec": "spec-review", "gate-result": "fail-review",
           # harmonic-forge#1891: Lane 2's completion and blocked posts.
           "completion": "review", "blocked": "unblock"},
}
#: The one value a Lane 2 `handoff` renders instead of `OWES["l2"]["handoff"]`.
PLAN_FIRST_OWES = "plan"
#: The value a Lane 1 `gate-result` renders instead of `OWES["l1"]["gate-result"]`
#: when `_sticky_wicket_owed` holds (harmonic-forge#997, #1099).
STICKY_OWES = "sticky-wicket"
#: harmonic-forge#1736 AC2: a repeat fire (the receipt already holds a verdict
#: through an earlier round) is decided by Astra's binding cross-family verdict.
STICKY_XF_OWES = "sticky-wicket-xf"

#: harmonic-forge#1564. A recorded R-0352 deferral whose trigger an operator
#: comment may have fired: a Lane 1 queue item like the sticky-wicket one, not
#: an `OWES` entry (no marker carries this kind), so `_queue_owes` never
#: indexes it. `skills/belt-and-suspenders/SKILL.md` rule 9 carries its row.
DEFERRAL_KIND = "deferral-trigger"
DEFERRAL_OWES = "handoff"
DEFERRAL_MARKER = f"{DEFERRAL_KIND} owes={DEFERRAL_OWES}"
#: The deferral comment's first line, `gh_issue.py`'s heading for a recorded
#: exception, built from the one constant that writes it.
_DEFERRAL_ANCHOR_RE = re.compile(
    re.escape(deferral_store.DEFERRAL_HEADING) + r" `(?:"
    + "|".join(re.escape(e) for e in deferral_store.RECORDED_EXCEPTIONS) + r")`")
#: The release grammar (harmonic-forge#1564 design amendment, operator
#: decision 1): a comment's first non-blank raw line is `go`, optionally
#: followed by one group or issue token. One constant, so tightening the token
#: class later is one edit. `deferral_store.RELEASE_SENTENCE` states it.
#: Operator decision 3 (2026-11-25): the token is a group (`R`, `E3`) or an
#: issue (`H2766`, `#2766`, `2766`): one letter with optional digits, or
#: digits with an optional `#`. A word (`go later`, `go ahead`) is not a release.
RELEASE_RE = re.compile(r"(?i)^go(\s+(?:[a-z]\d*|#?\d+))?[.!]?$")
#: One belt interval (the canonical `--interval 300`). A `filing` entry whose
#: thread shows no deferral comment yet is kept this long: a just-filed issue
#: can read as an empty thread before its comment count catches up.
DEFERRAL_NO_ANCHOR_GRACE = dt.timedelta(seconds=300)


def _sticky_owes(repo: str, issue: int, comments: list[dict]) -> str | None:
    """The owed value for an uncovered sticky-wicket trigger, or None:
    `sticky-wicket-xf` on a repeat fire (harmonic-forge#1736 AC2), else
    `sticky-wicket`."""
    if not _sticky_wicket_owed(repo, issue, comments):
        return None
    import sticky_receipt  # noqa: PLC0415 -- imports this module; deferred to break the cycle

    # An owed pair always lies after the receipt's `through`, so any recorded
    # verdict is through an earlier round: the pair is a repeat fire.
    receipt = sticky_receipt.read(repo, issue)
    return STICKY_XF_OWES if sticky_receipt.invocations(receipt) else STICKY_OWES


def _sticky_wicket_owed(repo: str, issue: int, comments: list[dict]) -> bool:
    """harmonic-forge#997: the countable sticky-wicket trigger, uncovered."""
    import sticky_receipt  # noqa: PLC0415 -- imports this module; deferred to break the cycle

    receipt = sticky_receipt.read(repo, issue)
    through = (int(receipt.get("through") or 0)
               if receipt and receipt.get("verdict") in sticky_receipt.VERDICTS else None)
    pair = sticky_receipt.owed(comments, through=through)
    if not pair or sticky_receipt.covered(repo, issue, pair[1]):
        return False
    # harmonic-forge#1019: a same-SHA blocked retry owes an AE re-post, not a verdict.
    if not sticky_receipt.gate_pair(comments, pair):
        return True
    return sticky_receipt.same_sha_retry(sticky_receipt.gate_details(comments)) is None


def _owed_to(self_lane: str | None, detail: str) -> bool:
    """True when a classified comment is this belt's news (harmonic-forge#851).

    `detail` is `_classify`'s second field: a marker's `kind=` value, or the
    first-line heading of a markerless post (always an `L2*`/`L3`/`Lane 3`
    status heading, which Lane 1 owes). `self_lane` is the belt's own
    `--queue-for` lane; `None` (a non-queue invocation) keeps every comment,
    exactly as before."""
    if self_lane is None:
        return True
    if detail.startswith("##"):
        owner: str | None = "l1"
    elif detail in KIND_OWNER:
        owner = KIND_OWNER[detail]
    else:
        return True
    return owner is None or owner == self_lane


def _queue_owes(lane: str, kind: str, body: str) -> str:
    """The ` owes=` value for a queued marker (harmonic-forge#851 AC2.1).

    `plan-first` is read from the body's LAST marker once fenced blocks and
    `>` quote lines are stripped: a handoff that quotes a superseded footer
    above its own must not take the quoted one's value (reforge ruling, fix 2).
    """
    if lane == "l2" and kind == "handoff":
        marker = _own_marker(body)
        field = _PLAN_FIRST_RE.search(marker) if marker else None
        return "implement" if field and field.group(1) == "false" else PLAN_FIRST_OWES
    return OWES[lane][kind]


#: Any `Lane 3 Gate Results` heading the posting tool accepts (`#{1,4}`, no
#: verdict required -- `post_lane_discussion.py`), so a markerless gate report
#: is still recognized as one.
_GATE_RESULT_HEADING = re.compile(r"^ {0,3}#{1,6}[ \t]+Lane 3 Gate Results\b", re.IGNORECASE)


def _gate_result_owes_review(body: str) -> bool:
    """Does Lane 1 owe a FAIL review on this gate result? (harmonic-forge#851
    AC1.6; retargeted from Lane 2 by harmonic-forge#1099)

    The verdict is read by `gate_ci.verdict_of`, the platform's canonical
    reader: the heading OR the `**Verdict:**` lead block, because most real
    reports carry a bare heading (preclose pass 1 survivor 1). Only a stated
    PASS (Lane 1 owes the close) or BLOCKED (Lane 1 owes the unblock) owes
    no review. FAIL, a heading/lead CONFLICT, and an unreadable verdict
    all queue: an undecidable report is emitted for the lane to read, never
    silently dropped."""
    return gate_ci.verdict_of(body) not in ("PASS", "BLOCKED")


def _is_gate_report(detail: str, body: str) -> bool:
    """Is this comment a Lane 3 gate report? One answer for both channels
    (sticky-wicket PATCH, epoch 2 pass 2): a `kind=gate-result` footer, or a
    `Lane 3 Gate Results` heading as the detail or on ANY visible line of the
    body (matching `gate_ci.looks_like_a_gate_report`, #1103 reforge fix 5),
    whatever the footer's kind. 74 of 98 real gate reports carry
    no gate-result footer (`post_lane_discussion.py`), and
    `mise run lane-comment` stamps `kind=discussion` by default."""
    if detail == "gate-result" or _GATE_RESULT_HEADING.match(detail):
        return True
    return any(_GATE_RESULT_HEADING.match(line)
               for line in _strip_quoted(body).splitlines())


def _fail_owed_to_l1(self_lane: str | None, detail: str, body: str) -> bool:
    """A gate result that owes a review is always Lane 1's news on the comment
    watch, whoever posted it (reforge ruling, fix 1; retargeted from Lane 2 by
    harmonic-forge#1099). Lane 1's belt watches only l2 and l3, so a FAIL
    stamped `LANE1` or `LANE-unset` would otherwise never print; the queue
    entry is a second channel, but it is newest-marker-wins, so a later
    unrelated comment would hide the FAIL on both channels. Never Lane 2's:
    Lane 2 takes work only from Lane 1."""
    if self_lane != "l1":
        return False
    if not _is_gate_report(detail, body):
        return False
    return _gate_result_owes_review(body)


#: Overlap `K`, in minutes. `query_since` reads from `min(watermark, now - K)`,
#: so the seam between cycles is re-read rather than assumed. 15 is a
#: deliberate over-cover of every prescribed interval (60s Lane 3, 90s Lane 2,
#: 300s Lane 1, 600s the sweep): the cost of re-reading is a larger response
#: the seen-set immediately dedups, and the cost of under-covering is a lost
#: comment. `SKILL.md` lists K as a parameter to tune from the first week's
#: tick log (harmonic-forge#599 AC3) -- it is named here so tuning it is an
#: edit to one constant with its rationale attached.
_OVERLAP_MINUTES = 15

#: harmonic-forge#1199 AC8. A watermark older than this means the belt was not
#: watching that target in the interim (e.g. a repo-scoped belt ran instead),
#: so the target starts fresh and primes rather than replaying the gap. Both
#: shorter constants (`_OVERLAP_MINUTES`, `MONITOR_LIFETIME_S`) are under a
#: normal gap between arms and would prime away #697's re-arm delivery.
_WATERMARK_STALE_HOURS = 24

#: Belt state, alongside `batch_auth`'s `~/.claude/state/batch-authorized.json`.
#: PERSISTENT, unlike the in-memory `since` this replaces: a restart previously
#: reset the window to `now`, silently skipping everything posted while the
#: belt was down -- which is exactly when a handoff is most likely to be missed.
_BELT_STATE = Path.home() / ".claude" / "state" / "belt"


def _wm_key(repo: str, issue: int) -> str:
    """Watermark key for one target. `/` is a path separator and `Watermarks`
    builds a filename from this, so it must not survive."""
    return f"{repo.replace('/', '__')}__{issue}"


def _parse_iso(stamp: str) -> dt.datetime:
    return dt.datetime.strptime(stamp, "%Y-%m-%dT%H:%M:%SZ").replace(
        tzinfo=dt.timezone.utc)


def _now() -> str:
    return dt.datetime.now(dt.timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def _run_git(worktree: str, *args: str) -> str | None:
    try:
        result = subprocess.run(["git", "-C", worktree, *args],
                                capture_output=True, text=True)
    except (OSError, UnicodeDecodeError):  # harmonic-forge#1416: an unreadable git reads as "could not check"
        return None
    if result.returncode != 0:
        return None
    return result.stdout.strip()


def _worktree_repo(worktree: str) -> str | None:
    url = _run_git(worktree, "remote", "get-url", "origin")
    if not url:
        return None
    match = _REMOTE_REPO_RE.search(url)
    return match.group("repo") if match else None


def _worktree_branch(worktree: str) -> str | None:
    branch = _run_git(worktree, "branch", "--show-current")
    if branch:
        return branch
    # Detached HEAD (a review worktree checked out at a bare SHA/branch
    # ref rather than a local branch) -- fall back to whatever ref name
    # is available, which still carries the issue number in its path.
    return _run_git(worktree, "rev-parse", "--abbrev-ref", "HEAD")


def resolve_worktree(worktree: str) -> tuple[tuple[str, int] | None, str]:
    """`(pair_or_None, reason)` -- harmonic-forge#570 AC6. A worktree that
    resolves to nothing is a common, *expected* resting state (a lane between
    issues sits on a detached HEAD), and silence there reads as "no new work"
    exactly the way an empty poll result does everywhere else in this module.
    So every caller gets the reason alongside the `None`, not just the pair.
    """
    branch = _worktree_branch(worktree)
    if not branch:
        return None, "not a git worktree (no HEAD ref could be read)"
    if branch == "HEAD":
        return None, ("detached HEAD with no branch name -- name targets "
                       "explicitly instead (--repo/--issues or --queue-for)")
    match = _BRANCH_ISSUE_RE.search(branch)
    if not match:
        return None, f"branch {branch!r} names no issue number"
    prefix = (match.group("prefix") or "").lower()
    issue = int(match.group("num"))
    if prefix:
        return (_PREFIX_REPO[prefix], issue), "resolved"
    repo = _worktree_repo(worktree)
    if not repo:
        return None, (f"branch {branch!r} names issue {issue} but the "
                       "origin remote could not be resolved")
    return (repo, issue), "resolved"


def discover_from_worktree(worktree: str) -> tuple[str, int] | None:
    """`(repo, issue)` from a worktree's current branch, or `None` if the
    path isn't a git worktree or its branch names no issue."""
    pair, _reason = resolve_worktree(worktree)
    return pair


def report_resolution(worktrees: list[str]) -> list[tuple[str, tuple[str, int] | None, str]]:
    """Print, to stderr, how many of `worktrees` resolved and why any did
    not -- harmonic-forge#570 AC6. Zero resolved out of a non-empty list is
    called out explicitly rather than left to read as "nothing to do"."""
    return _report_resolutions([(path, *resolve_worktree(path)) for path in worktrees])


def _report_resolutions(
    resolutions: list[tuple[str, tuple[str, int] | None, str]],
) -> list[tuple[str, tuple[str, int] | None, str]]:
    """`report_resolution`'s reporting half, over resolutions already computed.

    Split out by harmonic-forge#590 so the poll cycle can report the SAME list
    it acts on -- it filters closed issues out via `drop_closed_targets`, and a
    reporter that re-resolved from paths would print a target the belt is not
    actually watching."""
    if not resolutions:
        return resolutions
    resolved = sum(1 for _, pair, _ in resolutions if pair is not None)
    print(f"[watch_lane_posts] worktree targets: {resolved}/{len(resolutions)} resolved",
          file=sys.stderr)
    for path, pair, reason in resolutions:
        if pair is None:
            print(f"[watch_lane_posts]   unresolved: {path} -- {reason}", file=sys.stderr)
    if resolved == 0:
        print(f"[watch_lane_posts] ZERO of {len(resolutions)} --worktrees target(s) "
              "resolved -- this belt is watching nothing from --worktrees. Name targets "
              "explicitly with --repo/--issues or --queue-for instead.", file=sys.stderr)
    return resolutions


def _fetch_comments(repo: str, issue: int, since: str) -> list[dict] | None:
    """Comments on `issue` last updated at or after `since`, from the same thread
    `_fetch_all_comments` reads (harmonic-forge#1393). It makes no GitHub call of its
    own: GitHub's `since` filters on a comment's last update, so filtering the
    shared thread on `updated_at` delivers new and edited comments exactly as the old
    `comments?since=` read did, without a URL that slides with the clock. Outside the
    tick loop no per-tick cache exists, so the thread (an issue read, then its pages,
    all conditional) is read here; it never falls back to page 1 only. A duplicate
    delivery is absorbed by the watermark plus the overlap window, as before.
    `None` on any failed read, never `[]`."""
    thread = _fetch_all_comments(repo, issue)
    if thread is None:
        return None
    return [c for c in thread if str(c.get("updated_at") or c.get("created_at") or "") >= since]


#: Triple-backtick fenced code blocks, DOTALL so a multi-line fence is one
#: match. harmonic-forge#583 preclose finding / this file's own R-0334
#: (`rules/lane-shorthand.md`): "a marker quoted as evidence never counts as
#: a transition. Fenced blocks are stripped before any marker is read." --
#: this file never actually did that stripping; it only mattered for `kind=`
#: before `posted-by` became lane-determining, but a quoted footer NOW
#: silently reassigns which lane the whole comment is attributed to (a Lane
#: 1 comment pasting a Lane 2 completion footer as evidence would otherwise
#: classify as a real Lane 2 completion). No poster's own tooling
#: (`l1_post.py`, `l2_post.py`) ever emits its real marker inside a fence,
#: so stripping fenced content before the marker search cannot hide a
#: genuine one -- only a quoted one.
#: Both wrappers delegate to the one shared reader,
#: `markdown_strip.visible_text` (harmonic-forge#1103 reforge): fenced and
#: indented code blocks and `>` quote lines, per CommonMark.


def _strip_fenced_blocks(body: str) -> str:
    return markdown_strip.visible_text(body)


def _strip_quoted(body: str) -> str:
    """`body` without code blocks or `>` quote lines."""
    return markdown_strip.visible_text(body)


def _completion_head(body: str) -> str | None:
    """harmonic-forge#1416: the head a Lane 2 completion reported, read only from
    the tool-written footer (`l2_post.py` stamps `head=<40-hex>` from git), never
    from narrative text. None when the footer carries no such field."""
    marker = _own_marker(body)
    if not marker:
        return None
    inner = marker.strip().removeprefix("<!--").removesuffix("-->")
    for field in inner.split(";"):
        match = re.fullmatch(r"\s*head=([0-9a-f]{40})\s*", field)
        if match:
            return match.group(1)
    return None


def _is_ancestor(worktree: str, ancestor: str, descendant: str) -> bool | None:
    """`git merge-base --is-ancestor`: True, False, or None when git failed."""
    try:
        result = subprocess.run(["git", "-C", worktree, "merge-base", "--is-ancestor",
                                 ancestor, descendant], capture_output=True, text=True)
    except (OSError, UnicodeDecodeError):
        return None
    return {0: True, 1: False}.get(result.returncode)


def _since_completion(worktree: str, reported: str) -> str | None:
    """harmonic-forge#1416: what the branch carries that the completion reporting
    `reported` did not. None when nothing (or when it cannot be decided: every
    failure is silent). Ancestry first, then an exact tree comparison of R
    replayed onto HEAD's base, so a clean rebase is silent and a whitespace-only
    amend is not."""
    if _run_git(worktree, "cat-file", "-e", f"{reported}^{{commit}}") is None:
        return None
    head = _run_git(worktree, "rev-parse", "--verify", "HEAD^{commit}")
    if not head or head == reported:
        return None
    ancestor = _is_ancestor(worktree, reported, head)
    if ancestor is None:
        return None
    if ancestor:
        count_text = _run_git(worktree, "rev-list", "--count", "--first-parent", f"{reported}..{head}")
        if not count_text or not count_text.isdigit() or int(count_text) == 0:
            return None
        count = int(count_text)
        return f"{count} commit{'' if count == 1 else 's'} after its last completion"
    base_r = _run_git(worktree, "merge-base", reported, "origin/main")
    base_h = _run_git(worktree, "merge-base", head, "origin/main")
    if not base_r or not base_h:
        return None
    try:
        replay = subprocess.run(["git", "-C", worktree, "merge-tree", "--write-tree",
                                 "--merge-base", base_r, base_h, reported],
                                capture_output=True, text=True)
    except (OSError, UnicodeDecodeError):
        return None
    if replay.returncode == 1:  # a conflicted replay: HEAD is not a clean rebase of R
        return "rework since its last completion"
    lines = replay.stdout.split("\n")
    tree = lines[0].strip() if replay.returncode == 0 and lines else ""
    if not re.fullmatch(r"[0-9a-f]{40,64}", tree):
        return None
    head_tree = _run_git(worktree, "rev-parse", "HEAD^{tree}")
    if not head_tree:
        return None
    return None if tree == head_tree else "rework since its last completion"


def _own_marker(body: str) -> str | None:
    """The comment's own footer: the LAST `l1-post` marker once fenced
    blocks and `>` quote lines are removed. The one reader `_classify` (the
    kind) and `_queue_owes` (`plan-first`) share, so a quoted older footer can
    never set either (sticky-wicket PATCH, epoch 2).

    harmonic-forge#1358 (operator rulings C, then A): the visible markers are
    walked last to first, and the first whose own `body-sha256` verifies
    against the text above it (or that carries none) is the comment's own. A
    footer copied after an unclosed fence no longer verifies, so the real
    footer before it wins; None only when no visible marker verifies."""
    markers = _visible_markers(body)
    for i in range(len(markers) - 1, -1, -1):
        match = markers[i]
        # Sticky-wicket PATCH: only the last marker may verify by carrying no
        # digest; an earlier one the walk-back reaches must carry one that
        # verifies, so a digestless example marker is never read as own.
        if i < len(markers) - 1 and not footer_digest.has_digest(match.group(0)):
            continue
        if footer_digest.marker_verifies(body, match.start(), match.group(0)):
            return match.group(0)
    return None


def _visible_markers(body: str) -> list[re.Match]:
    """Every `l1-post` marker in `body` lying wholly inside text
    `markdown_strip.visible_text` keeps (not fenced, indented or quoted), as
    matches on the original body so their positions are real."""
    merged: list[list[int]] = []
    for start, end in markdown_strip.kept_spans(body):
        if merged and merged[-1][1] == start:
            merged[-1][1] = end
        else:
            merged.append([start, end])
    return [m for m in _MARKER_RE.finditer(body)
            if any(a <= m.start() and m.end() <= b for a, b in merged)]


def unverified_marker(body: str) -> str | None:
    """The last visible marker, verified or not (harmonic-forge#1358). Only
    `sticky_receipt` reads it, to keep counting an edited Lane 1 rework as a
    round (operator ruling 2026-11-13); every other reader uses `_own_marker`."""
    markers = _visible_markers(body)
    return markers[-1].group(0) if markers else None


def _comment_unedited(comment: dict) -> bool:
    """GitHub's own record shows the comment unedited (`_carry_forward.unedited`,
    harmonic-forge#1694 D108). Fails closed. The one signal an author cannot
    forge: a `body-sha256` is computed by the author."""
    import _carry_forward  # noqa: PLC0415 -- a sibling; lazy, it imports the gate readers
    return _carry_forward.unedited(comment)


def grants(comment: dict, lane: str, kind: str) -> bool:
    """harmonic-forge#1694 reforge (operator D146): may this comment GRANT,
    i.e. admit a branch or clear a block, as a `kind` post by `lane`? Strict.

    THE RULE (sticky-wicket issuecomment-7368139134): every admit or clear
    decision reads `grants`; every block decision reads `may_be`. One strict
    reader for both made every block fail open. The one named exception is
    `check_lane3_ready`'s AC5 gate-ran test, which keeps its own stricter
    `kind=gate-result` reader and fails closed (a fresh AE at the head).

    True only when the comment's OWN marker (`_own_marker`: visible, walked
    back until one verifies; the last may carry no digest, as `l2_post` and
    `post_lane_discussion` write, but a digest present must verify) names
    `kind` with a `posted-by` that maps to `lane`, never the heading fallback,
    and GitHub shows the comment unedited. For `kind="gate-result"` (D147) an
    own `kind=discussion; posted-by=LANE3` marker counts too when the body is
    a gate report (`_is_gate_report`): 74 of 98 real gate reports carry it."""
    body = comment.get("body") or ""
    marker = _own_marker(body)
    if not marker:
        return False
    kind_match = _KIND_RE.search(marker)
    if not kind_match:
        return False
    posted_by_match = _POSTED_BY_RE.search(marker)
    own_lane = _POSTED_BY_LANE.get(posted_by_match.group(1) if posted_by_match else None, "l1")
    own_kind = kind_match.group(1)
    if own_lane != lane:
        return False
    if own_kind != kind and not (
            kind == "gate-result" and lane == "l3" and own_kind == "discussion"
            and _is_gate_report(own_kind, body)):
        return False
    return _comment_unedited(comment)


def may_be(comment: dict, kind: str) -> bool:
    """harmonic-forge#1694 reforge (operator D146): MIGHT this comment be a
    `kind` post? Permissive; every block decision reads it (see `grants`).

    True when any visible marker (`_visible_markers`: not fenced, indented or
    quoted; verified or not, edited or not) names `kind`.

    For `kind="gate-result"` (epoch-1 sticky-wicket PATCH,
    issuecomment-7370347246, amended AC1) it is also true for any body the
    platform's own visible-text recognizer calls a gate report: a `Lane 3
    Gate Results` heading (`_is_gate_report`, `gate_ci.looks_like_a_gate_report`)
    or a `## L3P`/`## L3F` token (`gate_ci.GATE_TOKEN`), whatever its
    `posted-by` or none, so `may_be` is never narrower than the platform.
    Precedence: a comment whose own marker GRANTS as another kind (not
    `gate-result` or `discussion`) is read as that kind, so a granting L2D,
    rework or retest quoting a gate heading clears rather than blocks."""
    body = comment.get("body") or ""
    if kind == "gate-result":
        own = _own_marker(body)
        own_kind = _KIND_RE.search(own) if own else None
        if own_kind and own_kind.group(1) not in ("gate-result", "discussion"):
            posted_by = _POSTED_BY_RE.search(own)
            own_lane = _POSTED_BY_LANE.get(posted_by.group(1) if posted_by else None, "l1")
            if grants(comment, own_lane, own_kind.group(1)):
                return False
    markers = [m.group(0) for m in _visible_markers(body)]
    for marker in markers:
        found = _KIND_RE.search(marker)
        if found and found.group(1) == kind:
            return True
    if kind != "gate-result":
        return False
    found = _classify(body)
    return (_is_gate_report(found[1] if found else "", body)
            or gate_ci.looks_like_a_gate_report(body)
            or gate_ci.GATE_TOKEN.search(markdown_strip.visible_text(body)) is not None)


def _classify(body: str) -> tuple[str, str] | None:
    """Returns `(lane, detail)` -- `detail` is the `kind=` value when a
    marker is present, or the matched heading text for a markerless l2/l3
    post -- or `None` if unclassifiable.

    The marker is checked before the heading (harmonic-forge#583): every
    lane's posting tool stamps one now, so it is the reliable, exact signal
    whenever present, and `posted-by` (when present) says which lane
    actually posted -- see `_POSTED_BY_LANE` above for the default that
    keeps every marker minted before this landed reading as `l1`, unchanged.
    The heading-match fallback below exists ONLY for the historical corpus
    posted before this landed (AC5) -- keep it; a comment already posted
    does not retroactively gain a marker.

    The marker search runs against the body with fenced code blocks
    stripped (`_strip_fenced_blocks`, R-0334) -- a marker quoted as
    evidence inside a fence must never be read as a real transition. The
    heading check below intentionally still uses the RAW body's first
    line: a heading is only ever meaningful as literally the first line of
    a real post, and no legitimate heading is fenced."""
    marker = _own_marker(body)
    if marker:
        kind_match = _KIND_RE.search(marker)
        if kind_match:
            kind = kind_match.group(1)
            posted_by_match = _POSTED_BY_RE.search(marker)
            posted_by = posted_by_match.group(1) if posted_by_match else None
            return _POSTED_BY_LANE.get(posted_by, "l1"), kind
    headline = _mark_retired_tokens(body.strip().split("\n", 1)[0])
    if _L2_HEADING_RE.match(headline):
        return "l2", headline
    if _L3_HEADING_RE.match(headline) or _GATE_RESULT_HEADING.match(headline):
        # harmonic-forge#1099 (preclose survivor 3): any heading level
        # `_is_gate_report` accepts is a Lane 3 post, so a markerless FAIL
        # under `#`, `###` or `####` reaches Lane 1 too.
        return "l3", headline
    return None


def _first_raw_line(body: str) -> str:
    """harmonic-forge#1564 sticky-wicket fix (b): the deferral's one reading
    rule, for the release and the anchor alike. The first non-blank line of
    the raw body, stripped; `""` when that line is indented code (4 or more
    leading spaces, or a tab). No rendering is modelled: a quote, fence, HTML
    comment or prose ahead of it is that line, so the caller's fullmatch
    fails, and the chat relay is the fallback (an accepted residual)."""
    for line in body.splitlines():
        if not line.strip():
            continue
        indent = line[:len(line) - len(line.lstrip())]
        return "" if "\t" in indent or len(indent) >= 4 else line.strip()
    return ""


def _stamped_lane1(body: str) -> bool:
    """Whether the comment's own footer reads `posted-by=LANE1` (only
    `post_lane_discussion.py` stamps it). Read from the raw marker, not
    `_classify`, which folds `LANE1`, `LANE-unset` and an absent field
    together into `l1`."""
    stamp = _POSTED_BY_RE.search(_own_marker(body) or "")
    return bool(stamp and stamp.group(1) == "LANE1")


def _deferral_trigger(comments: list[dict],
                      operator_login: str | None) -> tuple[str, int | None]:
    """harmonic-forge#1564: where a recorded R-0352 deferral stands on its
    thread. Pure.

    Sticky-wicket fix (a): every signal acted on is bound to the recorded
    `operator_login` by `deferral_store.same_login` (casefolded). Fix (b):
    the anchor and the release each fullmatch `_first_raw_line`.

    The anchor is the LAST comment whose first raw line is exactly
    `gh_issue.py`'s heading for a recorded exception, by the recorded login
    (any login only for an entry without one: the anchor is the comment's
    existence check, not a signal); with none, `("no-anchor", None)`. Each
    later comment, in order:

    - a verified Lane 1 `handoff` by the recorded login discharges the
      deferral (`("discharged", None)`), the backfill fallback to
      `l1_post.py`'s own discharge;
    - a post stamped `posted-by=LANE1` by the same login clears a pending
      release;
    - an unclassified comment by the recorded login is a release when its
      first raw line fullmatches `RELEASE_RE`.

    Post-verdict #1: an entry with no recorded login binds no thread signal.
    No handoff, clear or release on its thread acts on it, from any account;
    it leaves by `l1_post.py`'s writer discharge, a closed or missing issue,
    or a missing anchor.

    `("queued", id)` names the newest release still pending; otherwise
    `("cleared", None)`."""
    def bound(comment: dict) -> bool:
        login = (comment.get("user") or {}).get("login")
        return deferral_store.same_login(login, operator_login)
    anchor = None
    for index, comment in enumerate(comments):
        if (_DEFERRAL_ANCHOR_RE.fullmatch(_first_raw_line(comment.get("body") or ""))
                and (not operator_login or bound(comment))):
            anchor = index
    if anchor is None:
        return "no-anchor", None
    pending: int | None = None
    for comment in comments[anchor + 1:]:
        body = comment.get("body") or ""
        kind = _classify(body)
        if kind == ("l1", "handoff") and bound(comment):
            return "discharged", None
        if _stamped_lane1(body) and bound(comment):
            pending = None
            continue
        if kind is not None:
            continue
        if bound(comment) and RELEASE_RE.fullmatch(_first_raw_line(body)):
            pending = comment.get("id")
    if pending is not None:
        return "queued", pending
    return "cleared", None


def _deferral_recorded_long_ago(entry: dict, now: "dt.datetime | None" = None) -> bool:
    """Whether a deferral entry is a `backfill`, or was recorded more than
    `DEFERRAL_NO_ANCHOR_GRACE` ago (an unparseable stamp counts as old)."""
    if entry.get("source") == "backfill":
        return True
    try:
        recorded = belt_candidates._parse_iso(entry["recorded_at"])
    except (KeyError, TypeError, ValueError):
        return True
    return (now or dt.datetime.now(dt.timezone.utc)) - recorded > DEFERRAL_NO_ANCHOR_GRACE


#: Retired lane tokens, and what replaced them. Read from the same registry
#: `gh_issue.py` checks issue bodies against (harmonic-forge#379) rather than
#: restated -- a second list is the drift this repo keeps paying for.
_RETIRED_TOKEN_RE = re.compile(
    r"\b(" + "|".join(re.escape(k) for k in RETIRED_ARTIFACTS
                      if re.fullmatch(r"L[123][A-Z]", k)) + r")\b"
) if any(re.fullmatch(r"L[123][A-Z]", k) for k in RETIRED_ARTIFACTS) else None


def _mark_retired_tokens(headline: str) -> str:
    """Annotate a retired lane token rather than reproducing it bare.

    harmonic-forge#609. The emitter stopped producing `L2P` at #583, but
    historical comments still carry it and this function renders a comment's
    first line straight into the lane's task display -- where it reads as
    current, because nothing said otherwise. An operator saw exactly that and
    had to correct Lane 1 by hand.

    Marking, not rewriting: the comment is an accurate record of what was
    posted in 2026-08 and must not be falsified. `## L2P` becomes
    `## L2P [retired -> L2S]`, which keeps the quote and stops the display
    teaching a token that no longer exists.
    """
    if _RETIRED_TOKEN_RE is None:
        return headline
    def _replace(match: re.Match) -> str:
        token = match.group(1)
        note = RETIRED_ARTIFACTS.get(token, "")
        successors = re.findall(r"`(L[123][A-Z])`", note)
        if not successors:
            return f"{token} [retired]"
        # " or ", not " -> ": L2P was replaced by a CHOICE between two tokens
        # (L2S for a plan, L2D for a completion), not by a sequence.
        return f"{token} [retired -> {' or '.join(successors)}]"
    return _RETIRED_TOKEN_RE.sub(_replace, headline)


# Queue-noise filters (operator ruling 2026-09-14, harmonic-forge#663). The belt listed every issue
# that ever got a handoff marker, including work that is not the lane's to
# pick up. Originally applied as search qualifiers (no extra calls); since
# harmonic-forge#686 removed the search these qualify, `queue_qualifiers`
# is `discover_queue`'s own label check below, not a second description of
# it -- the preclose finding was that the two had already drifted apart
# once the search was deleted: this function kept its old signature and
# docstring, unused, while `discover_queue` reimplemented the same two
# labels inline from the constants directly.
_LANE1_OWNED_LABEL = "tooling-exception"   # Lane 1 implements these
_NEVER_QUEUED_LABEL = "epic"               # never implemented directly
def queue_qualifiers(repo: str, lane: str) -> frozenset[str]:
    """Labels that keep work that isn't `lane`'s off its queue -- called
    from `discover_queue` per candidate issue (harmonic-forge#686; `repo`
    is accepted for a stable call shape and possible future per-repo
    exceptions, unused today).

    No milestone scoping (operator ruling 2026-09-14): measured live, the
    active resonance-chain workgroup sits in hrse's `3.0`/`Later` milestones,
    so excluding "future" milestones dropped the lane's actual queue."""
    labels = {_NEVER_QUEUED_LABEL}
    if lane in ("l2", "l3"):
        labels.add(_LANE1_OWNED_LABEL)
    return frozenset(labels)


def _bare_repo(repo: str, issue: int) -> str:
    """A tick-log ref in the ONE format `belt_report` accepts.

    `repo` is owner-qualified everywhere in this module (`vitalharmony/hrse`),
    but `belt_mechanics.REF_FORMAT` is `<repo>#<number>` and the reader's regex
    excludes `/`. Writing the owner-qualified form produces a "malformed entry"
    finding for every marker and drops it from the per-repo event counts —
    telemetry that reports zero events for a repo the belt is actively
    surfacing work in, which is the false-confidence failure this log exists to
    refuse (harmonic-forge#685 preclose finding).
    """
    return f"{repo.rsplit('/', 1)[-1]}#{issue}"


_LEADING_REF_RE = re.compile(r"^(?P<repo>[^\s#]+)#(?P<issue>\d+)\s")


def _record_line_refs(tick: "TickLog | None", lines: Iterable[str]) -> None:
    """Record every belt-emitted line as a matched-and-emitted tick ref
    (harmonic-forge#685 preclose finding 3). `queue_cycle` and
    `branch_ahead_lines` are the two emit sites `comment_watch_cycle`'s own
    `record_match`/`record_emit` pair never reached -- both print a
    `<repo>#<issue> ...` row with no tick call beside it, so every AE/sweep/
    queued-for-l3/branch-ahead event they surface was invisible to the log
    `belt_report.py` reads, even on a belt that otherwise ticked correctly.

    A `left-queue-for-<lane>` row is a RETRACTION, not a detection -- it
    names an issue that dropped out, carrying no marker to record, so it is
    deliberately skipped here rather than recorded as a match."""
    if tick is None:
        return
    for line in lines:
        if "left-queue-for-" in line:
            continue
        m = _LEADING_REF_RE.match(line)
        if m is None:
            continue
        ref = _bare_repo(m.group("repo"), int(m.group("issue")))
        tick.record_match(ref)
        tick.record_emit(ref)


def read_queue_candidates(
    repos: Iterable[str],
    lane: str,
    *,
    now: "dt.datetime | None" = None,
    base_dir: Path | None = None,
) -> set[tuple[str, int]]:
    """`(repo, issue)` pairs recorded recently whose newest entry is
    queue-eligible FOR `lane` (harmonic-forge#691 AC2') -- a thin wrapper
    over `belt_candidates.read_candidates` bound to THIS repo's live
    `QUEUE_KINDS`/`QUEUE_POSTERS`, so a candidate this function returns is
    always a candidate `discover_queue` would also consider eligible on
    that same tuple's kind/poster, not merely "some kind, some poster,
    recently."

    This is the replacement source for the no-worktree inbound coverage
    harmonic-forge#686 removed (a fresh Lane 2 `plan`, Lane 1 `handoff`/
    `rework`/`ready-for-l3`/`ae`/`sweep`, or Lane 3 spec/gate-result has no
    worktree until the other side acts on it, harmonic-forge#596/#618) --
    filtered by kind and poster, not just repo and age, which is what
    keeps the candidate set at single digits per tick instead of the
    kind-less design's measured ~200-calls/tick risk. No GitHub call on
    this side, still: `discover_queue`'s own per-issue re-check against the
    live comment thread is what actually decides membership."""
    #: harmonic-forge#1891 post-verdict R3: Lane 1 reads `repos` twice below.
    repos = list(repos)
    pairs = belt_candidates.read_candidates(
        repos, lane,
        queue_kinds=QUEUE_KINDS, queue_posters=QUEUE_POSTERS,
        any_poster_kinds=QUEUE_ANY_POSTER_KINDS,
        now=now, base_dir=base_dir,
        #: Opt into the safe reader-side unlink (AC3') here, the one real
        #: call site that runs against the production directory -- a test
        #: never should (see `belt_candidates.read_candidates`'s own
        #: docstring on why the default is off).
        prune=True,
    )
    if lane == "l1":
        #: harmonic-forge#1891 (Q13): the store keeps one entry per issue, so a
        #: `discussion` from Lane 2, Lane 3 or an unlaned session overwrites a
        #: queued Lane 2 `completion` or `blocked`. Such a discussion never ends
        #: either one (`_ends_l2_status`), so it must not end Lane 1's candidacy
        #: here: the pair stays a candidate and `discover_queue` decides from
        #: the thread. A Lane 1 discussion still ends it. Every discussion stays
        #: recorded for the comment watch (harmonic-forge#1516) and
        #: `_offer_superseded` (harmonic-forge#1141).
        pairs |= belt_candidates.read_candidates(
            repos, lane,
            queue_kinds={lane: ("discussion",)},
            queue_posters={lane: ("l2", "l3", "unknown")},
            now=now, base_dir=base_dir, prune=False,
        )
    return pairs


def read_watched_discussion_candidates(
    repos: Iterable[str],
    watch: Iterable[str],
    *,
    now: "dt.datetime | None" = None,
    base_dir: Path | None = None,
) -> "dict[tuple[str, int], dt.datetime]":
    """`(repo, issue)` -> `posted_at` for recorded candidates whose newest entry
    is a `discussion` posted by a lane this belt watches, no older than the
    replay horizon (harmonic-forge#1516).

    A Plan-First ratification is a Lane 1 `discussion` (R-0375 names it Lane 2's
    owed comment-watch work), and Lane 2 usually has no branch on the issue yet,
    so `discovered` never holds it and `comment_watch_cycle` never read it. The
    store already knows the issue because the posting tool recorded it. This
    reads that store through the one shared reader (`belt_candidates.
    read_candidates`), so there is no second reader of the file format and no
    GitHub call. `queue_cycle` still takes only `QUEUE_KINDS`: a `discussion`
    is deliberately not queue-eligible (harmonic-forge#618), and the comment
    watch is where it is read.

    The window is the replay horizon (`_WATERMARK_STALE_HOURS`), the age past
    which nothing replays anywhere else in this file. `prune` stays off: the
    queue reader owns the store's pruning."""
    posted_at: "dict[tuple[str, int], dt.datetime]" = {}
    belt_candidates.read_candidates(
        repos, "watch",
        queue_kinds={"watch": ("discussion",)},
        queue_posters={"watch": tuple(sorted(watch))},
        max_age_days=_WATERMARK_STALE_HOURS / 24,
        now=now, base_dir=base_dir, prune=False, posted_at_out=posted_at,
        honor_closed=False,
    )
    return posted_at


def split_live_discussion_candidates(
    candidates: "dict[tuple[str, int], dt.datetime]",
    arm_pairs: "set[tuple[str, int]] | None",
    allow_priming: bool,
) -> "tuple[dict[tuple[str, int], dt.datetime], set[tuple[str, int]]]":
    """`(live, arm_pairs)`: which recorded discussion candidates `comment_watch_cycle`
    reads from their recorded post instead of priming (harmonic-forge#1516).

    A target this belt has never read is primed on first sight, and that would
    swallow the very post a recorded candidate exists to announce. What priming
    protects against is history already on the thread at ARM time, so only the
    candidates present at a genuine first arm (`arm_pairs is None` and
    `allow_priming`) are left to prime like any worktree target. Every candidate
    that appears later, and every candidate on a re-arm over an existing
    seen-set (`allow_priming` False: the posts that landed between two
    monitors, harmonic-forge#697), is live."""
    if arm_pairs is None:
        arm_pairs = set(candidates) if allow_priming else set()
    live = {pair: at for pair, at in candidates.items() if pair not in arm_pairs}
    return live, arm_pairs


#: `_search_candidates` was here. It ran `gh api -X GET search/issues`
#: once per repo per kind per cycle -- an issue-number-free, account-wide
#: scan -- and was the last caller of the search API in this file.
#: Removed by harmonic-forge#686: DESIGN.md's own ruling is that GitHub
#: enriches and does not discover, "regardless of which pull loop arms
#: it", and the operator restated it as "You NEVER scan the repo EVER
#: looking for work." `discover_queue` now takes its candidates from what
#: the belt already holds. Do not reintroduce a search here: retiring
#: the account-wide sweep (harmonic-forge#659) removed one flag and the
#: same call simply continued under `--queue-for`, which is how it survived.

def _issue_meta(repo: str, issue: int) -> tuple[str | None, set[str] | None, str | None]:
    """`(state, label names, milestone title)` for `issue` from ONE issue
    read, or `(None, None, None)` if the fetch failed (harmonic-forge#952:
    the milestone rides in the same read) (harmonic-forge#854: the state comes
    from the same call that already read the labels, so retiring a closed
    issue costs no extra REST call).

    A per-issue, bounded lookup — enrichment on a number `discover_queue`'s
    caller already holds, never a search. Restores the `queue_qualifiers`
    filter (`-label:epic`, `-label:tooling-exception` for l2/l3) that
    `_search_candidates` used to apply as a search qualifier before
    harmonic-forge#686 removed the search it was a qualifier ON — leaving the
    filter defined and correct but never called, and an epic or a
    Lane-1-owned Tooling Exception issue free to land on Lane 2/3's queue the
    moment its worktree exists."""
    cached = _TICK_META.get((repo, issue)) if _TICK_READS_ON else None
    if cached is not None:
        return cached
    result = _read_issue_meta(repo, issue)
    if _TICK_READS_ON and result[0] is not None:  # a read (or a confirmed-missing) is kept; a failure is not
        _TICK_META[(repo, issue)] = result
    return result


#: `(repo, issue)` -> the `comments` count of the issue's most recent read. The page
#: count of the thread comes from it (harmonic-forge#1393): a page's ETag changes only
#: when that page does, so a comment that opens page 2 is found only through the count.
_ISSUE_COMMENTS: dict[tuple[str, int], int] = {}
#: `(repo, issue)` -> the state `_fetch_all_comments`' own issue read reported
#: (harmonic-forge#1564 final post-verdict #5). `discover_queue` clears it before
#: an issue's first read and consults it after the thread read, so a closed
#: state from any read this call made wins over an earlier failed read.
_READ_STATE: dict[tuple[str, int], str] = {}
#: The issue states that end an issue's tick (harmonic-forge#1564 terminal-state
#: patch): once any read reports one, no later read in the tick replaces it.
_TERMINAL_STATES = frozenset({"closed", "missing"})


def _note_read_state(repo: str, issue: int, state: str | None) -> None:
    """Record one issue read's state for this tick (harmonic-forge#1564
    terminal-state patch). A failed read (`None`) records nothing, and a
    closed or missing state already recorded is final: a later open read in
    the same tick never overwrites it."""
    if state is None or _READ_STATE.get((repo, issue)) in _TERMINAL_STATES:
        return
    _READ_STATE[(repo, issue)] = state


def _read_issue_meta(repo: str, issue: int) -> tuple[str | None, set[str] | None, str | None]:
    account = _account_of(repo)
    try:
        resp = _etag_cache.conditional_get(account, f"repos/{repo}/issues/{issue}", _COUNTER)
        if resp.status in (200, 304) and resp.body:
            meta = json.loads(resp.body)
            _ISSUE_COMMENTS[(repo, issue)] = int(meta.get("comments") or 0)
            milestone = (meta.get("milestone") or {}).get("title")
            return (str(meta["state"]), {str(label["name"]) for label in meta["labels"]},
                    str(milestone) if milestone else None)
        # harmonic-forge#866: a 404 means the issue is gone only when this
        # account can see the repo itself; a private repo read with the wrong
        # account 404s too, and must stay unreadable, never retire a real issue.
        # harmonic-forge#1564 preclose #4: a deleted issue answers 410 Gone.
        if resp.status in _GONE_STATUSES and _confirmed_missing(repo, issue):
            print(f"[watch_lane_posts] {repo}#{issue} not found (repo readable as {account}): "
                  "retiring its candidate", file=sys.stderr)
            return "missing", None, None
        print(f"[watch_lane_posts] issue read failed for {repo}#{issue} as {account}: "
              f"HTTP {resp.status}", file=sys.stderr)
        return None, None, None
    except Exception as exc:  # noqa: BLE001 — reported, not swallowed
        print(f"[watch_lane_posts] issue read failed for #{issue}: {exc}",
              file=sys.stderr)
        return None, None, None


def _fail_may_reach(repo: str, issue: int, lane: str) -> bool:
    """Whether a FAIL on `issue` may wake `lane`: never for a missing issue
    (harmonic-forge#866, nothing to fix), nor for an epic or a Lane-1-owned
    Tooling Exception issue (`queue_qualifiers`). An unreadable label set fails
    open for l1, as `discover_queue` does, and closed for l2/l3
    (harmonic-forge#1828 AC2): it cannot rule out a Lane-1-owned Tooling
    Exception issue."""
    # The milestone is ignored here on purpose (harmonic-forge#952): a FAIL on
    # an in-flight branch must reach its lane whatever the release.
    state, labels, *_ = _issue_meta(repo, issue)
    if state == "missing":
        return False
    if labels is None and lane in ("l2", "l3"):
        return False
    return not (labels is not None and labels & set(queue_qualifiers(repo, lane)))


_STATUS_LINE = re.compile(r"^HTTP/[\d.]+\s+(\d{3})\b")


#: The issue-read statuses that can mean the issue is gone: 404, and 410 for
#: a deleted issue (harmonic-forge#1564 preclose #4: a deleted deferral read
#: as unreadable failed its repo's every tick).
_GONE_STATUSES = (404, 410)


def _confirmed_missing(repo: str, issue: int) -> bool:
    """Whether `issue` is definitely gone: its read 404s or 410s AND
    `repos/{repo}` reads 200 under the same account (harmonic-forge#866). A
    private repo read with the wrong account 404s too, so a 404 alone is
    never enough. Every issue reader that fails open on an unreadable issue
    asks this first, so no reader keeps a missing issue alive that another
    retires."""
    return (_http_status(repo, f"repos/{repo}/issues/{issue}") in _GONE_STATUSES
            and _http_status(repo, f"repos/{repo}") == 200)


def _http_status(repo: str, path: str) -> int | None:
    """The final HTTP status of a `gh api --include` read of `path`, from the
    status line (never gh's error prose), or None when it cannot be read
    (harmonic-forge#866). Any exception -- a timeout, gh missing -- is None:
    this runs inside `_issue_meta`'s error path and must never escape it."""
    try:
        raw = gh_as(_account_of(repo), ["api", "--include", path], check=False, counter=_COUNTER)
    except Exception:  # noqa: BLE001 -- unreadable is the safe answer here
        return None
    codes = [int(m.group(1)) for line in (raw or "").splitlines()
             if (m := _STATUS_LINE.match(line.strip()))]
    return codes[-1] if codes else None  # the last status line: a redirect's comes first


def _fetch_all_comments(repo: str, issue: int) -> list[dict] | None:
    """Every comment on `issue`, or `None` if the fetch itself failed --
    every page is required, not optional (harmonic-forge#570 preclose
    finding; harmonic-forge#1393 reads them as explicit conditional pages in
    place of `--paginate`): a caller deciding "newest classified comment" off page
    1 of a 50+-comment thread silently picks the wrong one. Two real
    harmonic-forge issues already exceed 30 comments.

    `None` (harmonic-forge#579 preclose finding) is distinct from `[]`
    for the same reason `discover_queue`'s own fetch-failure return
    distinguishes them: a caller
    that can't tell "this issue genuinely has zero comments" from "the
    call raised" cannot decide whether it's safe to conclude the issue
    carries no ball to pick up. Without this, the retired account-wide
    sweep's fail-open re-check of a stale queued issue's open-state
    (`_issue_is_open`) was defeated eight lines later: the state check
    correctly kept a rate-limited issue as a candidate, but this function
    still silently returned `[]` for it, so it was excluded from `queued`
    anyway and reported as `left-queue-for-l1` -- indistinguishable from
    the issue actually having been resolved.

    `None` also covers a thread that could not be read whole this tick
    (harmonic-forge#1830): its length still differs from the issue's
    comment count after the one refreshed re-read. A partial thread is
    never returned, because no caller can tell it from a complete one.
    It also covers a multi-page thread whose second pass returns a
    different comment-id sequence (harmonic-forge#1833)."""
    cached = _TICK_THREADS.get((repo, issue)) if _TICK_READS_ON else None
    if cached is not None:
        return cached  # harmonic-forge#958 AC5: one full-thread read per issue per tick
    # harmonic-forge#1393: the page count comes from this tick's issue read (one
    # conditional `issues/{n}` read, shared with `_issue_meta`), then every page is
    # read conditionally. An edited comment does not change the issue's ETag but does
    # change its page's, so the pages are read even when the issue read was a 304.
    state, *_ = _issue_meta(repo, issue)
    _note_read_state(repo, issue, state)
    if state is None or state == "missing":
        return None  # no readable issue, so no readable thread (never `[]`: that reads as no work)
    comments = _read_thread_pages(repo, issue, _ISSUE_COMMENTS.get((repo, issue)))
    if comments is not None:
        count = _ISSUE_COMMENTS.get((repo, issue))
        if count is not None and len(comments) != count:
            # The thread moved while its pages were read (a comment deleted or added
            # between two page reads shifts every boundary): refresh the count once and
            # read the pages again (harmonic-forge#1393 AC3). A thread still off after
            # that is not a complete read, so it is a failed one (harmonic-forge#1830):
            # `None`, which every caller already holds on, never the short list, which a
            # caller would take as the whole thread (the comment watch then advanced its
            # watermark past the missing comment for good). Nothing is memoized, so the
            # next tick re-reads it.
            _note_read_state(repo, issue, _read_issue_meta(repo, issue)[0])
            count = _ISSUE_COMMENTS.get((repo, issue))
            comments = _read_thread_pages(repo, issue, count)
            if comments is not None and len(comments) != count:
                if not (_TICK_READS_ON and (repo, issue) in _TICK_SHORT_NOTED):
                    print(f"[watch_lane_posts] {repo}#{issue}: thread read short after retry "
                          f"({len(comments)} of {count}); holding this tick", file=sys.stderr)
                if _TICK_READS_ON:
                    if (repo, issue) not in _TICK_SHORT_NOTED:
                        # harmonic-forge#1831: the first held read of this issue this
                        # tick advances its streak; at N, one stdout line per episode.
                        streak = _SHORT_STREAK.get((repo, issue), 0) + 1
                        _SHORT_STREAK[(repo, issue)] = streak
                        if streak >= _SHORT_STREAK_N and (repo, issue) not in _SHORT_ANNOUNCED:
                            try:
                                print(f"operator-owed: belt-thread-held {repo}#{issue} thread read "
                                      f"short on {streak} consecutive ticks ({len(comments)} of "
                                      f"{count}); its posts are not emitted until a complete read "
                                      "(harmonic-forge#1831)", flush=True)
                            except (OSError, ValueError):
                                # Not delivered, so not announced: the next held tick (this
                                # process or a restarted belt) prints it again (#1831 pass 1).
                                pass
                            else:
                                # Recorded only once delivered, as deliver_comment_lines does
                                # (#697); line first, then the store, so a crash between them
                                # can only repeat the line from the next process.
                                _SHORT_ANNOUNCED.add((repo, issue))
                                _save_held_announced()
                    _TICK_SHORT_NOTED.add((repo, issue))
                return None
    if comments is not None and not _same_thread_again(repo, issue, comments):
        # harmonic-forge#1833: the pages moved during the read (a second pass differs), so
        # the right length is not a whole thread. The #1830 failed read: None, nothing
        # memoized, the next tick re-reads.
        print(f"[watch_lane_posts] {repo}#{issue}: thread moved during its read "
              f"({len(comments)} comments, second pass differs); holding this tick", file=sys.stderr)
        return None
    if comments is not None:
        # harmonic-forge#1831: a complete read ends any hold episode.
        _SHORT_STREAK.pop((repo, issue), None)
        if (repo, issue) in _SHORT_ANNOUNCED:
            _SHORT_ANNOUNCED.discard((repo, issue))
            _save_held_announced()
    if comments is not None and _TICK_READS_ON:
        _TICK_THREADS[(repo, issue)] = comments
    return comments


def _read_thread_pages(repo: str, issue: int, count: int | None) -> list[dict] | None:
    """The thread's pages, read conditionally, deduplicated by comment id, or `None` if
    any page fails. `count` is the issue's `comments` field, or None when unknown."""
    pages = -(-count // _PAGE_SIZE) if count is not None else _MAX_PAGES  # 0 comments: no page to read
    comments: list[dict] = []
    seen: set = set()
    account = _account_of(repo)
    for page in range(1, min(pages, _MAX_PAGES) + 1):
        try:
            resp = _etag_cache.conditional_get(
                account, f"repos/{repo}/issues/{issue}/comments?per_page={_PAGE_SIZE}&page={page}",
                _COUNTER)
        except Exception as exc:  # noqa: BLE001 — reported, not swallowed
            print(f"[watch_lane_posts] comment fetch failed for #{issue}: {exc}", file=sys.stderr)
            return None
        if resp.status not in (200, 304) or resp.body is None:
            # reported, not swallowed (this used to swallow silently; a quota
            # exhaustion here previously read as "every issue has no comments,"
            # i.e. no work, which is exactly the failure this protocol refuses
            # everywhere else)
            print(f"[watch_lane_posts] comment fetch failed for #{issue}: "
                  f"page {page} HTTP {resp.status}", file=sys.stderr)
            return None
        try:
            items = json.loads(resp.body)
        except json.JSONDecodeError:
            return None
        if not isinstance(items, list):
            return None
        for item in items:
            # a comment added or deleted between two page reads shifts the page
            # boundary; the id keeps it from being delivered twice
            key = item.get("id") if isinstance(item, dict) else None
            if key is not None and key in seen:
                continue
            seen.add(key)
            comments.append(item)
        if count is None and len(items) < _PAGE_SIZE:
            break  # no count to bound the loop: stop at the first short page
    return comments


def _same_thread_again(repo: str, issue: int, comments: list[dict]) -> bool:
    """harmonic-forge#1833: whether a second pass of the thread's pages returns the same
    comment-id sequence. A deletion plus an insertion between two page reads keeps the
    length equal to the count while a comment moves onto a page already read, so length
    alone cannot accept a multi-page read. One page is one GET and cannot shift across a
    boundary, so a thread of at most `_PAGE_SIZE` comments (or an unknown count, which the
    length check also skips) is accepted as read. Unchanged pages come back 304."""
    count = _ISSUE_COMMENTS.get((repo, issue))
    if count is None or count <= _PAGE_SIZE:
        return True
    again = _read_thread_pages(repo, issue, count)
    return again is not None and [c.get("id") for c in again] == [c.get("id") for c in comments]


#: Comments per thread page, and a ceiling on pages read for one issue (a 5,000-comment
#: thread is not a thing; the cap only bounds a bad count).
_PAGE_SIZE = 100
_MAX_PAGES = 50


def _issue_is_open(repo: str, issue: int) -> bool:
    """Live open/closed check for one issue (harmonic-forge#579 AC4) --
    used only for `extra_issues` candidates a caller cannot otherwise vouch
    for as open. On fetch failure, treat the issue as still open (fail toward
    keeping it queued), unless it is confirmed missing (harmonic-forge#866).

    harmonic-forge#958 AC5: it reads through `_issue_meta`, so one
    `issues/{n}` read per tick serves both. `_issue_meta` already returns
    "missing" only after `_confirmed_missing`, and `None` on any other failure."""
    state, *_ = _issue_meta(repo, issue)
    if state == "missing":
        return False
    if state is None:
        return True
    return state != "closed"


def _retire_imc(repo: str, issue: int) -> None:
    """harmonic-forge#1124 AC3: the belt's backstop for an IMC waiver whose
    close the hook missed. The state comes from this cycle's `_issue_meta`
    read, so no extra API call; never interrupts the cycle."""
    try:
        import imc_waiver  # noqa: PLC0415
        key = imc_waiver.issue_key(repo, issue)
        if key:
            imc_waiver.retire(key, reason="closed", known_closed=True, blocking=False)
    except BaseException as exc:  # SystemExit too: the belt keeps cycling
        print(f"[watch_lane_posts] imc retire failed for {repo}#{issue} (non-fatal): {exc}",
              file=sys.stderr)


def _prune_batch(batch_state_path: Path | None) -> None:
    """harmonic-forge#1124 AC5: one BATCH prune per belt cycle. Through
    `imc_waiver.prune_batch`, so the belt still imports nothing from
    `tools/hooks` itself (`test_the_belt_does_not_import_batch_auth`)."""
    try:
        import imc_waiver  # noqa: PLC0415
        imc_waiver.prune_batch(batch_state_path)
    except Exception as exc:
        print(f"[watch_lane_posts] batch prune failed (non-fatal): {exc}", file=sys.stderr)


def discover_queue(repo: str, lane: str,
                   candidates_for_repo: set[int],
                   store_read_at: "dt.datetime | None" = None,
                   marker_ids: "dict[int, int | None] | None" = None,
                   retired_out: "set[int] | None" = None,
                   read_out: "dict[int, str | None] | None" = None,
                   ) -> tuple[dict[int, str], bool]:
    """`{issue: kind}` for every open issue currently queued to `lane` --
    an l1-post marker whose kind is one of `QUEUE_KINDS[lane]` is the
    LATEST classified comment on that issue. Self-clearing: once anything
    is posted after that marker, the issue drops out on its own, so there
    is no separate "done" bookkeeping anywhere.

    A `## L2 Finding` comment is deliberately skipped when updating
    `last_kind` (harmonic-forge#580 AC1): it is visible to `_classify` (so
    a human or a different consumer of raw comments can see it), but it
    must not itself change ANY lane's queue membership. Before this fix, a
    finding posted after a `ready-for-l3` marker made `last_kind` become
    `('l2', ...)`, which failed the `last_kind[0] == 'l1'` check below and
    silently dropped a genuinely queued issue out of Lane 3's belt -- the
    exact live reproduction the issue's own AC1 names.

    harmonic-forge#1007: when `marker_ids` is a dict, it is filled with each
    queued issue's marker comment id -- the comment that set `last_kind`, or
    the newest comment for a markerless sticky-wicket item -- so the offer
    state can tell a new marker of the same kind from a repeat.

    harmonic-forge#1564: when `retired_out` is a set, it receives each issue
    whose recorded deferral this call discharged because the issue is closed
    or missing, so `queue_cycle` retracts its item even on a cycle whose
    other fetch failed (preclose #12).

    harmonic-forge#1564 post-verdict #5: when `read_out` is a dict, it
    receives every open candidate whose own read completed this call, mapped
    to its fresh marker or None, even when another candidate's fetch failed and
    the call returns `({}, False)`. `queue_cycle` decides each item from its
    own read: a failed fetch on one issue never masks another's."""
    kinds = QUEUE_KINDS[lane]
    posters = QUEUE_POSTERS[lane]
    any_poster = QUEUE_ANY_POSTER_KINDS.get(lane, ())
    #: harmonic-forge#686. `candidates` was an account-wide `search/issues`
    #: scan -- one call per repo per kind per cycle, with no worktree and no
    #: issue number anywhere in it. That is precisely what DESIGN.md's own
    #: ruling forbids: *"GitHub enriches; it does not discover … never an
    #: independent, issue-number-free account-wide scan … regardless of which
    #: pull loop arms it"* (harmonic-forge#640, restated by the operator
    #: 2026-09-18: *"You NEVER scan the repo EVER looking for work."*)
    #:
    #: The ruling was written into the Lane 1 section and the code was
    #: lane-agnostic, so every lane's belt scanned -- the account-wide
    #: sweep was retired for this in harmonic-forge#659 and the same
    #: call simply continued under `--queue-for`.
    #:
    #: The caller now supplies the candidate set from what it already holds:
    #: worktree-resolved issue numbers, plus any `--repo/--issues` a human or
    #: another lane handed it. `_fetch_all_comments` below still enriches each
    #: one -- enrichment on a known number was never in question.
    candidates = set(candidates_for_repo)
    if not candidates:
        return {}, True

    read_before = store_read_at or dt.datetime.now(dt.timezone.utc)
    excluded = queue_qualifiers(repo, lane)
    queued: dict[int, str] = {}
    fetch_failed = False
    failed_issues: set[int] = set()
    unread_issues: set[int] = set()

    def retire(issue: int, state: str) -> None:
        # Marked at detection, which depends only on this issue's own
        # state read: another issue's failed comment fetch below still
        # reports the repo unreliable, but no longer stops this mark
        # (harmonic-forge#854 sticky-wicket ruling). Never an entry posted
        # after the store was read.
        belt_candidates.retire_candidate(repo, issue, read_before=read_before)
        # harmonic-forge#1564: a closed or missing issue's deferral is over.
        # Lane 1's store, so Lane 1's belt only (preclose #1, #13).
        if lane == "l1" and deferral_store.discharge_deferral(repo, issue, state) \
                and retired_out is not None:
            retired_out.add(issue)
        if state == "closed":
            _retire_imc(repo, issue)
        # Not a `read_out` item: a closed or missing issue leaves by its
        # own rules (`retired_out` here, the closed mark on the next
        # successful cycle, harmonic-forge#854), which this leaves as is.
        unread_issues.add(issue)

    for issue in candidates:
        _READ_STATE.pop((repo, issue), None)
        # harmonic-forge#854 (REFORGE): a closed issue is queued to no lane,
        # checked before the label exclusion so closed epics and Tooling
        # Exception issues are retired too. No in-process cache decides this:
        # the state comes from this cycle's read, and a retired pair leaves the
        # candidate set because its store entry is marked closed, which
        # `read_candidates` skips and a fresh `record_candidate` clears. An
        # unreadable state is treated as open (AC4).
        state, labels, *rest = _issue_meta(repo, issue)
        _note_read_state(repo, issue, state)
        milestone = rest[0] if rest else None
        if state in _TERMINAL_STATES:
            retire(issue, state)
            continue
        if labels is None and lane in ("l2", "l3"):
            # harmonic-forge#1828 AC1/AC4: an unreadable label set cannot show
            # the `tooling-exception` exclusion below, and a Lane 1 Tooling
            # Exception issue must never be handed to Lane 2 or 3, so the
            # candidate is held this cycle and retried on the next. Copies the
            # comment-fetch-failure branch, never a plain `continue`: an issue
            # absent from `failed_issues` would land in `read_out` with no
            # marker and be retracted with a stdout `left-queue-for-<lane>`.
            # Lane 1's own queue keeps failing open, so a read outage never
            # hides Lane 1's work.
            print(f"[watch_lane_posts] {repo}#{issue}: labels unreadable; "
                  f"not queued to {lane} this cycle", file=sys.stderr)
            fetch_failed = True
            failed_issues.add(issue)
            continue
        if labels is not None and labels & excluded:
            # `queue_qualifiers`' filter, restored per-issue (harmonic-forge#686
            # preclose finding): an epic, or -- for l2/l3 -- a Lane-1-owned
            # Tooling Exception issue, is never queued to this lane even if a
            # worktree or an explicit --issues handed it in as a candidate.
            # Called through the shared function rather than reimplemented
            # from the constants here, so the two cannot drift apart again
            # (a second preclose finding: this block used to do exactly
            # that, leaving `queue_qualifiers` itself an untested orphan).
            continue
        # harmonic-forge#1382 P3: `active` is consulted only for a milestoned
        # candidate, so only one reads it -- an unmilestoned candidate (all of
        # forge's) makes no milestones read, as before @current-release.
        if milestone and ((active := _active_milestones(repo)) is None
                          or (active and milestone not in active)):
            # harmonic-forge#952: outside the operator's live releases
            # (`active_milestones` in projects.toml). Reported on stderr only:
            # a stdout line would wake every lane on every tick. The store
            # entry is left alone, so adding the milestone to the list queues
            # it again on the next tick, until the candidate ages out
            # (DEFAULT_MAX_AGE_DAYS).
            print(f"skipped-out-of-release {repo}#{issue} milestone={milestone}",
                  file=sys.stderr)
            continue
        last_kind: tuple[str, str] | None = None
        last_body = ""
        last_id: int | None = None
        comments = _fetch_all_comments(repo, issue)
        if (later := _READ_STATE.get((repo, issue))) in _TERMINAL_STATES:
            # harmonic-forge#1564 terminal-state patch: a closed or missing state
            # from ANY read of this issue this tick (the read above, the thread
            # read's own issue read, its retry, the count-mismatch re-read) is
            # terminal, and is checked before the fetch failure below: a thread
            # that failed to read never carries a closed issue forward. The issue
            # is retired exactly as an early closed state is, never classified,
            # queued or offered (`_note_read_state` keeps a later open read from
            # replacing it).
            retire(issue, later)
            continue
        if comments is None:
            # harmonic-forge#602 (found by an out-of-family review). `None` is
            # a FAILED fetch, distinct from `[]`. The note below was written
            # when nothing diffed this function's result against a previous
            # cycle, so yielding no classified comments was genuinely benign.
            # harmonic-forge#596 added exactly that diff -- `queue_cycle`
            # emits `left-queue-for-<lane>` for a prior key absent from the new
            # queue whenever the repo is considered successful -- which turned
            # this into a live retraction: a transient failure on ONE issue
            # tells the lane the ball moved on. Repo-level `fetch_ok` was the
            # fix for a repo-level failure and does not reach an issue-level
            # one, so this reports the repo as unreliable for this cycle.
            # harmonic-forge#854: the loop still finishes, so a closed issue
            # later in the set is marked whatever this issue's fetch did.
            fetch_failed = True
            failed_issues.add(issue)
            continue
        sticky = _sticky_owes(repo, issue, comments) if lane == "l1" else None
        for comment in comments:
            # harmonic-forge#579 introduced the `None` (failed) vs `[]`
            # (genuinely zero) distinction this loop now depends on; #602
            # retired the `or ()` that erased it. The note that used to sit
            # here said a failed fetch yielding no classified comments was
            # "not a regression" -- true only while nothing diffed this
            # function's result against a previous cycle, which #596 changed.
            classified = _classify(comment.get("body", ""))
            if (lane == "l1" and classified is not None and last_kind is not None
                    and last_kind[0] == "l2" and last_kind[1] in _L2_STATUS_KINDS
                    and not _ends_l2_status(*classified, comment.get("body", ""))):
                # harmonic-forge#1891 preclose pass 1 survivor 1: a queued Lane 2
                # completion or blocked is skipped past like a finding, so a later
                # non-queue post from Lane 2, Lane 3 or an unlaned session (a
                # `discussion`) never retracts or hides it. Only Lane 1's post,
                # or a newer Lane 1 queue item, ends it.
                continue
            # F1099 preclose pass 2 survivor 2: a gate report is never skipped
            # as a Lane 2 finding, whatever its footer kind says.
            if classified is not None and (not _is_l2_finding(*classified)
                                           or _is_gate_report(classified[1], comment.get("body", ""))):
                last_kind = classified
                last_body = comment.get("body", "")
                last_id = comment.get("id")
        newest_id = comments[-1].get("id") if comments else None
        deferral = deferral_store.deferral_entry(repo, issue) if lane == "l1" else None
        if deferral is not None:
            # harmonic-forge#1564: an operator comment on a recorded R-0352
            # deferral. Set first, so every owed kind below overwrites it.
            outcome, trigger_id = _deferral_trigger(comments, deferral.get("operator_login"))
            if outcome == "discharged":
                deferral_store.discharge_deferral(repo, issue, "a Lane 1 handoff followed it")
            elif outcome == "no-anchor":
                if _deferral_recorded_long_ago(deferral):
                    deferral_store.discharge_deferral(
                        repo, issue, "its thread carries no R-0039 deferral comment by its filing login")
            elif outcome == "queued":
                queued[issue] = DEFERRAL_MARKER
                if marker_ids is not None:
                    marker_ids[issue] = trigger_id
        if not last_kind:
            if sticky:
                queued[issue] = f"gate-result owes={sticky}"
                if marker_ids is not None:
                    marker_ids[issue] = newest_id
            continue
        poster, kind = last_kind
        if _is_gate_report(kind, last_body):
            # A gate report is a gate result for queueing purposes whatever its
            # footer says: markerless, or footered kind=discussion (the shared
            # `_is_gate_report`, so both channels recognize the same comments).
            kind = "gate-result"
        if kind not in kinds or (poster not in posters and kind not in any_poster):
            # harmonic-forge#997: the newest comment owes Lane 1 nothing, but an
            # uncovered sticky-wicket trigger still does. Stateless: re-emitted on
            # every tick until a receipt covers it. Owed plan/spec reviews win, so
            # the trigger never hides them.
            if sticky:
                queued[issue] = f"gate-result owes={sticky}"
                if marker_ids is not None:
                    marker_ids[issue] = newest_id
            continue
        if kind == "gate-result" and not _gate_result_owes_review(last_body):
            # harmonic-forge#851 AC1.6: a PASS or BLOCKED owes no review; Lane 1
            # owes the close or the unblock, which its own belt does not queue.
            # An uncovered sticky-wicket trigger still does (F1099 preclose
            # survivor 1: a BLOCKED newest after a FAIL must not drop it).
            if sticky:
                queued[issue] = f"gate-result owes={sticky}"
                if marker_ids is not None:
                    marker_ids[issue] = newest_id
            continue
        if sticky and kind in ("completion", "blocked"):
            # harmonic-forge#1891: an uncovered sticky-wicket trigger wins over
            # a newest Lane 2 completion or blocked, as it did before those
            # were queue kinds -- the trigger is owed first and never hidden.
            queued[issue] = f"gate-result owes={sticky}"
            if marker_ids is not None:
                marker_ids[issue] = newest_id
            continue
        owes = (sticky if kind == "gate-result" and sticky
                else _queue_owes(lane, kind, last_body))
        queued[issue] = f"{kind} owes={owes}"
        if marker_ids is not None:
            marker_ids[issue] = last_id
    if read_out is not None:
        for issue in candidates - failed_issues - unread_issues:
            read_out[issue] = queued.get(issue)
    if fetch_failed:
        return {}, False
    return queued, True


def branch_ahead_without_completion(worktree: str, repo: str, issue: int) -> str | None:
    """harmonic-forge#583 AC4. A report string when `worktree`'s current
    branch carries commits ahead of `origin/main` that no completion post
    has announced on `(repo, issue)` -- the exact failure this issue names
    three times in one day (hrse#586, hrse#1675, hrse#1676): a branch
    finishes and the issue thread never says so, and only a human noticing
    reconciles the two. Returns `None` when there's nothing ahead to report,
    or when the LATEST `l2`-classified comment on the issue already is a
    completion whose footer `head=` covers the branch (harmonic-forge#1416:
    new commits, an amend or a non-clean rebase after it are announced; a
    completion with no `head=` stays silent) -- silence there is the correct, steady state, not
    a gap (contrast with this module's "empty reads as no new work"
    principle: this function's `None` is a real, checked negative, not an
    unattempted check).

    `origin/main` specifically, not a bare `main` -- a worktree's local
    `main` ref can itself be stale; comparing against the remote-tracking
    ref is what "ahead of the branch a merge would land on" actually means.
    Silently reports nothing (rather than raising) when `origin/main` can't
    be resolved at all -- an unfetched or non-standard remote is a worktree
    configuration question this function has no business surfacing as a
    lane-completion finding.

    A FAILED comment fetch (`_fetch_all_comments` returning `None` --
    quota exhaustion, a transient 5xx) is also reported as `None`
    (harmonic-forge#583 preclose finding), never as "no completion posted":
    unlike `discover_queue`, where a failed fetch degrading to "no new
    classified comments this cycle" is a harmless no-op, HERE it would
    turn "I could not check" into a false positive assertion that a real
    completion doesn't exist. Silence for one cycle (the next successful
    poll re-checks from scratch) is the correct failure mode, not a
    confident wrong answer.

    A `finding` posted after the real completion must not un-classify it
    either (same #580 invariant `_is_l2_finding` protects in
    `discover_queue`, applied here too) -- a finding is a defect report,
    not a status transition, and must never overwrite the LATEST
    non-finding `l2` event when this function decides whether a completion
    already exists."""
    base = _run_git(worktree, "merge-base", "HEAD", "origin/main")
    if not base:
        return None
    count_text = _run_git(worktree, "rev-list", "--count", f"{base}..HEAD")
    if not count_text or not count_text.isdigit():
        return None
    count = int(count_text)
    if count == 0:
        return None
    # harmonic-forge#1393 (token-sinks T2): a Tooling Exception branch never receives a
    # Lane 2 completion, so the notice would be permanent noise for whichever lane gets
    # it. An unreadable label set suppresses it for this tick: unknown is not owed work.
    _state, labels, *_ = _issue_meta(repo, issue)
    if labels is None or "tooling-exception" in labels:
        return None
    comments = _fetch_all_comments(repo, issue)
    if comments is None:
        return None
    last_l2: tuple[str, str] | None = None
    last_l2_at: str | None = None
    last_l2_body = ""
    for comment in comments:
        classified = _classify(comment.get("body", ""))
        if classified is not None and not _is_l2_finding(*classified) and classified[0] == "l2":
            last_l2 = classified
            last_l2_at = comment.get("created_at")
            last_l2_body = comment.get("body", "")
    branch = _worktree_branch(worktree) or "?"
    if last_l2 is not None and _is_l2_completion(*last_l2):
        # harmonic-forge#1416: a completion exists. Silent unless the branch carries work
        # that completion did not report (its footer's `head=`); a completion with no
        # `head=` (every one posted before #1416) or any git failure stays silent.
        reported = _completion_head(last_l2_body)
        since = _since_completion(worktree, reported) if reported else None
        if since is None:
            return None
        return f"{repo}#{issue} branch {branch} has {since}"
    plural = "" if count == 1 else "s"
    tail = "with no completion posted"
    return (f"{repo}#{issue} branch {branch} is {count} commit{plural} ahead of "
            f"origin/main {tail}")


#: harmonic-forge#1393 (token-sinks T2): the branch-ahead notices already announced, one
#: key per (repo, issue, branch, HEAD sha), beside the belt's watermarks. The old dedupe
#: compared the whole report string, which changes with the commit count, so one branch
#: woke Lane 2 sixty-one times; a restarted watcher (every 1800 s) also forgot it.
def _notice_lane(queue_for: str | None) -> str:
    """The lane this belt serves: the session's own `LANE` (the Monitor inherits it),
    else `--queue-for`. Not the `--watch` label: a Lane 3 belt only watches `l1`."""
    digit = re.fullmatch(r"[lL]?([123])", (os.environ.get("LANE") or "").strip())
    return f"l{digit.group(1)}" if digit else (queue_for or "none")


def _branch_notices_path(lane: str, workspace: str | None = None, scope: str = "all") -> Path:
    """One notice store per belt (lane, workspace, scope), named by
    `belt_heartbeat.key`, so Lane 1's belt announcing a HEAD never silences Lane 2's,
    and two repo-scoped belts of one lane never prune each other's keys as out of
    scope (harmonic-forge#1713 pass-2 #2)."""
    if _belt_heartbeat is not None:
        name = _belt_heartbeat.key(lane, workspace or "none", scope)
    else:
        name = re.sub(r"[^A-Za-z0-9_-]", "_", f"{lane}-{workspace or 'none'}-{scope}")
    return _BELT_STATE / f"branch-ahead-notified-{name}.json"


def _legacy_notices_path(lane: str) -> Path:
    """The per-lane store main used before per-belt stores (#1713 fix C). Read
    only, to seed a belt's first store; never written or removed here, since a
    sibling scoped belt seeds from it too."""
    return _BELT_STATE / f"branch-ahead-notified-{re.sub(r'[^A-Za-z0-9_-]', '_', lane) or 'none'}.json"


def _in_scope(key: str, scope: str) -> bool:
    """A notice key (`owner/repo#N|branch|head`) belongs to a belt of `scope`
    (`all`, one `owner/repo`, or several joined by `+`)."""
    if str(scope or "all").strip().lower() == "all":
        return True
    repo = key.split("#", 1)[0].lower()
    return repo in {s.strip().lower() for s in str(scope).split("+")}


def _load_notices(path: Path) -> dict[str, str]:
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {}
    return {str(k): str(v) for k, v in data.items()} if isinstance(data, dict) else {}


def _save_notices(path: Path, notices: dict[str, str]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_name(f"{path.name}.{os.getpid()}.tmp")
    tmp.write_text(json.dumps(notices, sort_keys=True), encoding="utf-8")
    os.replace(tmp, path)


def branch_ahead_lines(
    resolutions: list[tuple[str, tuple[str, int] | None, str]],
    last_ahead: dict[str, str | None],
    notices_path: Path | None = None,
    route: "Callable[[list[str]], list[str]] | None" = None,
    legacy_path: Path | None = None,
    scope: str = "all",
) -> list[str]:
    """One poll cycle's worth of AC4 output lines, factored out of `main()`
    (harmonic-forge#583 preclose finding) so this is directly unit-testable
    rather than only reachable through argv.

    Takes EVERY resolved worktree unconditionally, with no dependence on
    `--watch` -- the preclose finding this exists to fix was a `"l2" in
    watch` gate that made the feature unreachable under every belt command
    `skills/belt-and-suspenders/SKILL.md` prescribes, because the lane that
    owns a worktree (Lane 2) is, by definition, watching OTHER lanes'
    posts (`--watch l1`), never its own. `last_ahead` is mutated in place
    (`main()`'s own state dict) so a worktree that stops resolving forgets
    its prior report rather than repeating it forever.

    harmonic-forge#1393: a notice is keyed by `(repo, issue, branch, HEAD sha)` and
    emitted once per key, not once per report string. With `notices_path` the
    announced keys persist across watcher restarts and are pruned when their
    worktree is no longer resolved (branch gone or issue closed).

    harmonic-forge#1713 preclose 8: with `route` (`main()` passes the AC2
    line-kind rule), the candidates are routed BEFORE anything is recorded, and
    only the lines `route` returns (the ones that stream) are recorded as
    announced, in `last_ahead` and in the notice store. A notice routed to the
    log stays unannounced, so a later poll, in this run or a re-armed one,
    streams it once the lane holds an entry that makes it owed. Returns the
    lines to print."""
    lines: list[str] = []
    notified = _load_notices(notices_path) if notices_path is not None else {}
    changed = False
    # Epoch-1 sticky-wicket PATCH fix C: a belt's first store is seeded from
    # the per-lane store main wrote, keeping only this belt's keys, and written
    # once, so a HEAD announced before the rename is not announced again.
    if notices_path is not None and legacy_path is not None and not notices_path.exists():
        notified = {k: v for k, v in _load_notices(legacy_path).items() if _in_scope(k, scope)}
        changed = True
    current_paths: set[str] = set()
    candidates: list[tuple[str, str, str]] = []
    # harmonic-forge#1745: one candidate per notice key per poll. Every other
    # path sharing a key is held in `extra[key]` and recorded (or forgotten)
    # with the candidate only after routing, never before (pitch finding 1).
    extra: dict[str, list[str]] = {}
    for path, pair, _reason in resolutions:
        current_paths.add(path)
        if pair is None:
            last_ahead.pop(path, None)
            continue
        repo, issue = pair
        report = branch_ahead_without_completion(path, repo, issue)
        if report is None:
            last_ahead[path] = None
            continue
        head = _run_git(path, "rev-parse", "HEAD")
        key = f"{repo}#{issue}|{_worktree_branch(path) or '?'}|{head}" if head else report
        if last_ahead.get(path) == key or key in notified:
            last_ahead[path] = key
            continue
        if key in extra:
            extra[key].append(path)
            continue
        extra[key] = []
        candidates.append((report, path, key))
    reports = [report for report, _path, _key in candidates]
    streamed = route(reports) if route is not None else reports
    remaining = list(streamed)
    for report, path, key in candidates:
        if report not in remaining:
            # Routed to the log: not announced. Forget any earlier key for this
            # path, and for every path sharing its key, so the next poll judges
            # them again.
            for shared in [path, *extra[key]]:
                last_ahead.pop(shared, None)
            continue
        remaining.remove(report)
        lines.append(report)
        for shared in [path, *extra[key]]:
            last_ahead[shared] = key
        if notices_path is not None:
            notified[key] = path
            changed = True
    if notices_path is not None:
        for key in [k for k, p in notified.items() if p not in current_paths]:
            del notified[key]
            changed = True
        if changed:
            try:
                _save_notices(notices_path, notified)
            except OSError as exc:
                print(f"[watch_lane_posts] branch notice state not saved: {exc}", file=sys.stderr)
    return lines


def manifest_repos(account: str, workspace: str | None = None) -> list[str]:
    """Every onboarded repo on `account`, from `projects.toml`.

    R-0122 requires the repo set to be DERIVED, not hand-maintained, and
    `projects.toml` is where this platform already derives it -- the manifest's
    own header says it exists because "duplication is the only source of drift,
    and drift here is silent: a repo missing from one copy still files issues,
    just onto the wrong board." harmonic-forge#596 first hardcoded four repos,
    then reached for `gh repo list`; the manifest is better than both. It costs
    no API call, it carries the checkout path, and it is the file a repo is
    onboarded through (R-0340), so a new repo is under the belt the moment it
    is onboarded rather than whenever someone remembers this list.

    `account` matters: ke'nekted is a separate account with separate
    credentials, and a vitalharmony-authed query against it returns EMPTY
    rather than erroring -- so filtering by account here is what keeps an
    unreachable repo from reading as a quiet one.
    """
    return sorted(p.repo for p in _manifest_projects(account, workspace) if p.repo)


def manifest_worktree_roots(account: str, workspace: str | None = None) -> list[str]:
    """Each onboarded repo's local checkout, from `projects.toml`.

    Uses the manifest's `checkout` rather than `<dir>/<repo name>`: HRSE2's
    directory is `HRSE2` while its manifest name is `hrse`, and harmonic-forge's
    checkout is `~/harmonic-forge` while its lane worktrees live in
    `~/Harmonic_Projects/`. A convention-based lookup gets both wrong -- it was
    tried in this issue and silently dropped hrse, the busiest repo of the four,
    reporting only `no checkout at ~/Harmonic_Projects/hrse`.

    A declared checkout that is not present is reported and skipped, not fatal:
    not everything is cloned, and the manifest deliberately keeps such a row
    rather than dropping it, "which would make a missing checkout
    indistinguishable from a repo nobody onboarded."
    """
    roots: list[str] = []
    for project in _manifest_projects(account, workspace):
        checkout = project.checkout
        if checkout is None:
            continue
        if (checkout / ".git").exists():
            roots.append(str(checkout))
        else:
            print(f"[watch_lane_posts]   {project.repo or project.name}: declared "
                  f"checkout {checkout} is not present -- skipped", file=sys.stderr)
    return roots


def _scope_roots(repo: str, account: str, workspace: str | None) -> set[str]:
    """The checkout root(s) of one repo, for a repo-scoped belt (harmonic-forge#1199)."""
    return {str(p.checkout) for p in _manifest_projects(account, workspace)
            if p.repo == repo and p.checkout is not None}


def _manifest_projects(account: str, workspace: str | None = None) -> list:
    try:
        projects = onboard_manifest.load()
    except Exception as exc:  # noqa: BLE001 — surfaced, never swallowed
        raise AccountReposUnavailable(
            f"could not read projects.toml: {exc}. Refusing to arm a belt on an "
            "unknown repo set -- an empty one reads as 'no work anywhere'.") from exc
    # harmonic-forge#820: `account` may name several, comma-separated ("vitalharmony,
    # harmonicarchitect"); one belt then covers every named account's repos, each polled through
    # its own slot (`_account_of`).
    accounts = {a.strip() for a in account.split(",") if a.strip()}
    selected = [p for p in projects
                if p.onboarded and p.repo and (p.account or "vitalharmony") in accounts]
    # harmonic-forge#917: a belt covers its own workspace only, so two workspaces'
    # sessions never queue the same issue. None (no --workspace) is every workspace,
    # which the canonical table never arms.
    if workspace is not None:
        selected = [p for p in selected if p.workspace == workspace]
    if not selected:
        where = f" in workspace {workspace!r}" if workspace is not None else ""
        raise AccountReposUnavailable(
            f"projects.toml declares no onboarded repos for account {account!r}{where} -- "
            "refusing to arm a belt that would watch nothing.")
    return selected


#: `SearchUnavailable` was here. It existed to distinguish "a `search/issues`
#: call failed" from "nothing is queued" -- meaningful only while
#: `_search_candidates` could raise it. harmonic-forge#686 removed the last
#: caller along with the search itself; `discover_queue` now fails closed on
#: an empty candidate SET (see its own docstring), which is a different
#: value with a different meaning and needs no exception to carry it.


class AccountReposUnavailable(Exception):
    """`gh repo list` failed or returned nothing usable (harmonic-forge#596).
    Fatal at arm time: a belt on an unknown repo set is worse than none."""


class RootNotARepo(Exception):
    """A path named to `--all-worktrees` is not a git repository
    (harmonic-forge#594). Raised, not warned: a named root is an assertion."""


def enumerate_worktrees(cwd: str | None = None) -> list[str]:
    """Every live worktree of the repo containing `cwd`, via `git worktree list`.

    harmonic-forge#590: Lane 1's belt is worktrees-first, and the set of
    worktrees is not static -- `~/Harmonic_Projects/.worktrees/<repo>-<issue>-impl` checkouts appear and
    vanish per issue. A hardcoded `--worktrees` list therefore narrows the belt
    silently, which is the failure mode this protocol exists to avoid.

    Enumeration is re-run every poll cycle, not once at arm time (#590 preclose
    finding): a list read at arm time cannot go stale *between sessions*, which
    is what a hardcoded list gets wrong, but it goes stale *within* one the
    moment Lane 2 creates a worktree -- and the belt would then be blind to that
    issue for the session's whole life, with no line saying so.

    Returns [] and stays quiet on failure -- `enumerate_repo_roots` is the layer
    that reports a root contributing nothing, because only it knows how many
    other roots there were.
    """
    try:
        out = subprocess.run(
            ["git", "worktree", "list", "--porcelain"],
            cwd=cwd, capture_output=True, text=True, check=True, timeout=15,
        ).stdout
    except (subprocess.SubprocessError, OSError):
        return []
    # harmonic-forge#762: Lane 1's fixed `*-l1-tools` worktrees are detached
    # at origin/main by design and name no issue. Skip them silently, so they
    # never add an "unresolved" line to a belt tick.
    return [path for path in (line.split(" ", 1)[1].strip()
                              for line in out.splitlines() if line.startswith("worktree "))
            if not os.path.basename(path.rstrip("/")).endswith("-l1-tools")]


def _git_common_dir(cwd: str | None = None) -> str | None:
    """The absolute `.git` common dir of the repo containing `cwd` -- the
    identity of a *repository*, shared by all of its worktrees. `None` if
    `cwd` is not inside a repo."""
    try:
        out = subprocess.run(
            ["git", "rev-parse", "--path-format=absolute", "--git-common-dir"],
            cwd=cwd, capture_output=True, text=True, check=True, timeout=15,
        ).stdout
    except (subprocess.SubprocessError, OSError):
        return None
    common = out.strip()
    if not common:
        return None
    # harmonic-forge#594: `~/harmonic-forge` is a symlink to
    # `~/Harmonic_Projects/harmonic-forge`. Two spellings of one repository must
    # collapse to one identity, or the duplicate-root report never fires for the
    # spelling pair most likely to be typed.
    return str(Path(common).resolve())


def enumerate_repo_roots(roots: list[str]) -> list[str]:
    """Union of every live worktree across each repo in `roots`, deduplicated
    by *repository*, reporting per root. `[]` means the repo containing CWD.

    Roots are NAMED, not inferred from the worktrees being watched
    (harmonic-forge#594). `git worktree list` only ever sees one repository, so
    a belt that must span hrse and harmonic-forge has to be told both -- and
    inferring the second from CWD made the command correct only when launched
    from the right directory, which is not a property a skill can arm.

    Three failures this makes loud. Each previously read as a healthy belt:

    - **Two roots, one repo.** Keyed by `--git-common-dir` with symlinks
      resolved, so `~/harmonic-forge` and `~/Harmonic_Projects/harmonic-forge`
      collapse to one identity and the duplicate is named.
    - **A named root that is not a repo** raises `RootNotARepo`. An explicitly
      named root contributing nothing is a typo, and arming a narrower belt
      than was asked for is the failure mode this whole protocol exists to
      refuse. (An unnamed CWD that is not a repo is only a warning -- nobody
      asserted it was one.)
    - **A root that contributes zero worktrees.** Invisible inside an aggregate
      count, so each root's own contribution is printed.
    """
    seen: dict[str, str] = {}          # common dir -> the root that claimed it
    discovered: set[str] = set()
    for root in (roots or [None]):
        label = root or "CWD"
        common = _git_common_dir(root)
        if common is None:
            if root is None:
                print("[watch_lane_posts]   root CWD: not a git repo -- contributes "
                      "nothing. Name the repo roots explicitly: "
                      "--all-worktrees <path> [<path> ...]", file=sys.stderr)
                continue
            raise RootNotARepo(
                f"--all-worktrees {root}: not a git repository. A named root that "
                "contributes nothing arms a narrower belt than you asked for, so "
                "this refuses rather than warns.")
        if common in seen:
            print(f"[watch_lane_posts]   root {label}: same repository as "
                  f"{seen[common]} -- contributes nothing new. Name a root in each "
                  "DIFFERENT repo the belt should span.", file=sys.stderr)
            continue
        seen[common] = label
        paths = enumerate_worktrees(root)
        print(f"[watch_lane_posts]   root {label}: {len(paths)} worktree(s)",
              file=sys.stderr)
        discovered.update(paths)
    return sorted(discovered)


#: Session cache of issues seen closed, keyed `(repo, issue)`. A closed issue's
#: abandoned `<repo>-<issue>-impl` checkout lingers until something prunes
#: it -- and its branch reads as "ahead of origin/main" forever, because
#: main took the work as a squash merge. Without this the belt offers six such
#: ghosts on this machine right now (harmonic-forge#590 preclose finding).
#: Cached because re-asking every cycle for a state that essentially never goes
#: back is pure quota.
#:
#: harmonic-forge#640 preclose finding: this comment used to justify the cache
#: by saying "an issue reopened mid-session is picked up by the suspenders'
#: repo-wide sweep." That sweep is retired for Lane 1 (harmonic-forge#640) and
#: was never armed for Lane 2 (whose own worktrees also flow through this same
#: cache) -- so a reopened issue is now, honestly, invisible to the process
#: that cached it as closed until that process restarts. Accepted, not fixed
#: here: expiring or re-verifying this cache is a separate, larger change than
#: this issue's scope, and a genuinely reopened issue is a rare enough event
#: that a belt restart (which already happens routinely) recovers it.
_CLOSED_SEEN: set[tuple[str, int]] = set()


def drop_closed_targets(
    resolutions: list[tuple[str, tuple[str, int] | None, str]],
) -> list[tuple[str, tuple[str, int] | None, str]]:
    """Demote any resolution whose issue is closed to unresolved, naming it.

    A worktree is evidence that work *was* started, not that it is live. The
    belt is worktrees-first precisely to bound itself to work that exists;
    an abandoned checkout for a merged issue is not that, and offering it
    fails AC1 in the permissive direction -- the same direction, if not the
    same scale, as the repo-wide scan #590 removed.
    """
    kept: list[tuple[str, tuple[str, int] | None, str]] = []
    for path, pair, reason in resolutions:
        if pair is None:
            kept.append((path, pair, reason))
            continue
        repo, issue = pair
        if pair in _CLOSED_SEEN or not _issue_is_open(repo, issue):
            _CLOSED_SEEN.add(pair)
            kept.append((path, None,
                         f"{repo}#{issue} is closed -- abandoned worktree, not live work"))
            continue
        kept.append((path, pair, reason))
    return kept


def priming_allowed(seen: "SeenSet") -> bool:
    """Only a belt's genuine first arm primes (harmonic-forge#697 AC1): an
    empty seen-set. Any recorded entry means an earlier arm already primed,
    and priming again would suppress the posts that landed between arms."""
    return not seen._state


def deliver_comment_lines(
    lines: list[str],
    seen: "SeenSet",
    watermarks: "Watermarks",
    deferred_advances: "list[tuple[str, str, dt.datetime]]",
    out=None,
) -> None:
    """Print and flush, THEN record delivery (harmonic-forge#697).

    The order is the whole point: promote PENDING to EMITTED and advance the
    deferred watermarks only once the lines are flushed. A process killed
    before this returns leaves the entries PENDING and the watermark behind
    them, so the next arm re-fetches and re-emits. One function, so the order
    is tested rather than left to `main()`'s loop (preclose finding 3).
    """
    out = out or sys.stdout
    for line in lines:
        print(line, file=out)
        out.flush()
    seen.promote_pending()
    for account, key, when in deferred_advances:
        watermarks.advance(account, key, when)
    deferred_advances.clear()


def comment_watch_cycle(
    targets: list[tuple[str, int]],
    watch: set[str],
    now: str,
    watermarks: "Watermarks",
    seen: "SeenSet",
    primed_targets: set[str],
    tick: "TickLog | None" = None,
    allow_priming: bool = True,
    deferred_advances: "list[tuple[str, str, dt.datetime]] | None" = None,
    self_lane: str | None = None,
    live_candidates: "dict[tuple[str, int], dt.datetime] | None" = None,
) -> tuple[list[str], bool]:
    """One comment-watch poll over `targets`, returning `(lines, fetch_failed)`.

    `live_candidates` (harmonic-forge#1516) maps a target to the `posted_at` of
    its recorded `discussion` (`split_live_discussion_candidates`). A live
    target with no watermark is read from that recorded time and is NOT primed:
    priming exists for history already on the thread at arm time, and this post
    arrived after it. Its watermark then advances as for any target, so the
    discussion is emitted once.

    `self_lane` (harmonic-forge#851) is the belt's own `--queue-for` lane. A
    comment whose kind another lane owes (`KIND_OWNER`) is treated exactly like
    a comment from an unwatched lane: not printed, not recorded as seen.

    Extracted from `main()`'s loop by harmonic-forge#599's preclose finding:
    every behavior AC1/AC3/AC4/AC6 name lived inside `while True:` with no seam
    to drive one cycle, so six separate mutations of it -- including
    advance-on-failure, the exact regression AC6 names -- left the suite green.
    Logic that cannot be called cannot be tested.

    Three properties this holds:

    - **The watermark advances only on that target's own success.** A `None`
      fetch is a failure, not an empty result, and the next cycle re-reads.
    - **Priming is PER TARGET.** A scalar cleared once per cycle meant a target
      whose first fetch failed never got a priming pass, and then replayed its
      whole overlap window as new on the next cycle -- priming inverted into the
      thing it prevents.
    - **What priming suppressed is named, not counted.** The overlap window
      reaches 15 minutes backwards, so priming can now swallow a handoff posted
      moments before arming. A count cannot tell the operator that happened;
      the refs can, and the entry is permanent.

    - **Only a genuine first arm primes** (harmonic-forge#697). `main()`
      passes `allow_priming=False` when the seen-set already holds entries, so
      a re-arm emits everything unseen in its overlap window instead of
      suppressing the posts that landed between two monitors.
    - **A target with a watermark never primes** (harmonic-forge#697
      preclose finding 1). `allow_priming` alone was not enough: a quiet
      first arm records nothing in the seen-set, so the next arm looked like
      a first arm again. A watermark is written on every successful fetch,
      so its presence proves an earlier arm already read this target.
    - **Emit is PENDING until printed** (harmonic-forge#697). The caller
      delivers through `deliver_comment_lines`, which flushes, promotes, and
      only then advances the watermark of a target that emitted (passed back
      in `deferred_advances`). An advance written before the flush let the
      next arm's query start after a still-PENDING comment, so it was never
      re-fetched (preclose finding 2).

    `fetch_failed` (harmonic-forge#638 preclose finding) is `True` if ANY
    target's fetch failed this cycle -- "I do not know" must never read as
    "nothing found" for backoff purposes. A rate-limited belt that also backs
    off is finding out about real work later than a belt that just keeps
    retrying at the armed cadence.
    """
    lines: list[str] = []
    fetch_failed = False
    for repo, issue in targets:
        account = _account_of(repo)
        target = f"{repo}#{issue}"
        mark = watermarks.get(account, _wm_key(repo, issue))
        horizon = _parse_iso(now) - dt.timedelta(hours=_WATERMARK_STALE_HOURS)
        if mark is not None and mark < horizon:
            # harmonic-forge#1199 AC8 (operator option A): nothing older than
            # the horizon replays, everything inside it is still read and
            # delivered, and the skipped interval is named, never silent.
            print(f"[watch_lane_posts] {target}: watermark {mark:%Y-%m-%dT%H:%M:%SZ} is older "
                  f"than {_WATERMARK_STALE_HOURS}h; posts before {horizon:%Y-%m-%dT%H:%M:%SZ} "
                  "are not replayed", file=sys.stderr)
            mark = horizon
        # harmonic-forge#1469 (sticky-wicket REFORGE): a target this belt has
        # never read (no watermark, not yet primed) is primed on first sight,
        # whatever the process-wide `allow_priming` says, and its first read
        # reaches back to the stale horizon. With no record of what was already
        # handled, the window width cannot decide it: a wide read without
        # priming replayed settled markers as live work (pass 1), a narrow read
        # dropped owed work older than 15 minutes (hrse#1810, pass 2). Priming
        # names every marker on the stdout PRIMED line and announces none, so
        # both failures are closed. A target with a watermark never takes this
        # branch (the #697 no-re-priming rule).
        # Reforge preclose pass 1: a watermark FILE that exists but cannot be
        # read means this target WAS read before, so it is not first sight.
        # It still reads back to the horizon (an unreadable mark gives no
        # floor), but it primes only where main did (`allow_priming`); its
        # settled markers are already in the seen-set, so an owed post the
        # seen-set does not hold is announced live, never silently primed.
        recorded = watermarks.recorded(account, _wm_key(repo, issue))
        live_since = (live_candidates or {}).get((repo, issue))
        if mark is None and not recorded and live_since is not None:
            # harmonic-forge#1516: a recorded discussion newer than arm. Read from
            # its own post time, so it is neither primed away nor replayed.
            mark = live_since
        first_sight = mark is None and not recorded and target not in primed_targets
        unreadable = mark is None and recorded
        since = query_since(horizon if (first_sight or unreadable) else mark,
                            _OVERLAP_MINUTES, _parse_iso(now))
        comments = _fetch_comments(repo, issue, since.strftime("%Y-%m-%dT%H:%M:%SZ"))
        if comments is None:
            print(f"[watch_lane_posts] {target}: comment fetch failed -- "
                  "watermark held, window will be re-read", file=sys.stderr)
            fetch_failed = True
            continue
        # harmonic-forge#1828 AC7 (operator decision 39): a Tooling Exception
        # issue is Lane 1's, so Lane 2 and 3 get no line for any post on it.
        # A successful fetch already filled the tick's meta cache, so this read
        # costs no REST call. Unreadable labels cannot rule a Tooling Exception
        # out, so the target defers like a failed fetch: watermark held.
        te_hold = False
        if self_lane in ("l2", "l3"):
            _state, labels, *_ = _issue_meta(repo, issue)
            if labels is None:
                print(f"[watch_lane_posts] {target}: labels unreadable -- "
                      "watermark held, window will be re-read", file=sys.stderr)
                fetch_failed = True
                continue
            te_hold = "tooling-exception" in labels
        priming = first_sight or (unreadable and allow_priming
                                  and target not in primed_targets)
        emitted_here = False
        suppressed: list[str] = []
        for comment in comments:
            classified = _classify(comment.get("body", ""))
            if classified is None:
                continue
            lane, detail = classified
            # harmonic-forge#1221: before every filter below, so a post owed to
            # another lane still refreshes this session's entry for the issue.
            if self_lane and lane != self_lane and _tasklist_owed is not None:
                try:
                    _tasklist_owed.record_if_stale(repo, issue, detail,
                                                   comment.get("created_at") or "")
                except Exception as exc:
                    print(f"[watch_lane_posts] {target}: task-list marker failed: {exc}",
                          file=sys.stderr)
            # harmonic-forge#1828 AC7: after the task-list refresh above, so only
            # the emitted line changes. Not owed and not deferred: the watermark
            # advances as for any read target.
            if te_hold:
                continue
            # harmonic-forge#1099 (preclose survivor 2): a gate report is never
            # Lane 2's news, whatever its footer's kind or posted-by says.
            if self_lane == "l2" and _is_gate_report(detail, comment.get("body", "")):
                continue
            # One predicate (sticky-wicket PATCH, epoch 2; harmonic-forge#1099):
            # a gate result that owes Lane 1 a review is its news whoever posted
            # it, so neither the poster-lane watch filter nor the ownership
            # filter may drop it.
            fail_for_l1 = _fail_owed_to_l1(self_lane, detail, comment.get("body", ""))
            if fail_for_l1:
                # The same label exclusion `discover_queue` applies, read only
                # on this rare path; an unreadable label set fails open, as there.
                fail_for_l1 = _fail_may_reach(repo, issue, self_lane)
            if not fail_for_l1 and (lane not in watch or not _owed_to(self_lane, detail)):
                continue
            cid = str(comment.get("id", ""))
            if cid and seen.settled(cid):
                continue
            if priming:
                if cid:
                    seen.add(cid, SeenSet.PRIMED)
                # harmonic-forge#921: the comment's own URL, so reading the swallowed
                # marker is one click. The REST comment object carries `html_url`;
                # the constructed form is the same permalink if a fixture omits it.
                url = comment.get("html_url") or (
                    f"https://github.com/{repo}/issues/{issue}#issuecomment-{cid}")
                suppressed.append(f"{target} {lane} — {detail} ({url})")
                continue
            if cid:
                seen.add(cid, SeenSet.PENDING)
            #: harmonic-forge#685. `created_at` is the COMMENT's own timestamp,
            #: not this tick's -- that distinction is the whole point of
            #: `record_emit`'s `posted_at` (harmonic-forge#519). A tick
            #: timestamp yields detection-to-action only; the interval between
            #: a marker being posted and a belt noticing it is the outage this
            #: telemetry exists to expose, and only the comment's own time can
            #: measure it.
            if tick is not None:
                #: `belt_mechanics.REF_FORMAT` is `<repo>#<number>` and
                #: `belt_report._REF` is `^[A-Za-z0-9._-]+#\d+$` -- no `/`. An
                #: owner-qualified `vitalharmony/hrse#1725` is rejected as a
                #: malformed entry and excluded from the per-repo counts, so a
                #: repo emitting on every tick would report `events=0` and trip
                #: the reader's own "silence is not evidence of quiet" alarm.
                #: `_bare_repo` is the only form the one reader accepts.
                tick.record_match(_bare_repo(repo, issue),
                                  posted_at=comment.get("created_at"))
                tick.record_emit(_bare_repo(repo, issue),
                                 posted_at=comment.get("created_at"))
            lines.append(f"{repo}#{issue} {lane} — {detail}")
            emitted_here = True
        if priming:
            primed_targets.add(target)
            if suppressed:
                # Named, not counted (harmonic-forge#599 preclose finding): the
                # overlap window reaches backwards into live work, so this list
                # can contain a handoff posted minutes before arming. The
                # seen-set entry is permanent and no state edit re-announces it (a
                # reset belt primes again, harmonic-forge#921), so this print, with
                # each marker's URL, is the only record the operator gets.
                print(f"[watch_lane_posts] {target}: primed (SUPPRESSED, not "
                      f"announced) {len(suppressed)} marker(s) already on the "
                      "thread at arm time:", file=sys.stderr)
                for line in suppressed:
                    print(f"[watch_lane_posts]     {line}", file=sys.stderr)
                print(f"[watch_lane_posts]   if one of those is live work, it "
                      f"will NOT be re-announced: open each URL above (or read "
                      f"{target}) and act on it from the thread.", file=sys.stderr)
                # harmonic-forge#697 AC4: stderr goes to a file no lane reads,
                # so suppression is also named on stdout, where the lane sees it.
                lines.append(f"{target} PRIMED at first arm, not announced: "
                             + "; ".join(s.split(" ", 1)[1] for s in suppressed))
        if emitted_here and deferred_advances is not None:
            deferred_advances.append((account, _wm_key(repo, issue), _parse_iso(now)))
        else:
            watermarks.advance(account, _wm_key(repo, issue), _parse_iso(now))
    return lines, fetch_failed


#: harmonic-forge#638 AC3: a single global cap would converge every lane's
#: backoff to the same ceiling, erasing any urgency ordering distinct base
#: intervals encode. Scaling the cap off each lane's own base interval
#: preserves that for free, whatever the base is set to. (harmonic-forge#651:
#: every lane's canonical base interval is now 300s -- see CANONICAL_BELTS --
#: so today all three back off to the same 3000s cap; this function still
#: scales per-base rather than to a shared constant, in case a future lane
#: is armed at a different interval again. harmonic-forge#640 preclose
#: finding: an earlier version of this example named the now-retired Lane 1
#: sweep's 600s/6000s interval, which had no referent once that sweep was
#: retired.)
#: harmonic-forge#680. The container lifetime every canonical belt runs inside,
#: in seconds — the SINGLE source for it. `belt_plan.MONITOR_TIMEOUT_MS` is
#: derived from this (`* 1000`) rather than declared separately, and the same
#: value is emitted to the poller as `--deadline-seconds`, so the deadline the
#: loop holds and the timeout the Monitor is given cannot disagree.
#:
#: This direction is deliberate: `CANONICAL_BELTS` below must embed the flag
#: (the arming gate compares PARSED argument values, so a flag absent from the
#: table would make every canonical command fail the comparison), and the table
#: lives here. Declaring the number in `belt_plan` and importing it here would
#: be a circular import.
MONITOR_LIFETIME_S = 1800

#: harmonic-forge#1007 AC3. Within ONE lane session, an item still queued
#: under the same marker is re-offered only this often, as a backstop for a
#: lane that saw the offer and then dropped it. A new lane session is
#: re-offered every queued item at once (AC1), so this is a reminder, not
#: the delivery. Eight Monitor windows: repeat wakeups per stale item fall
#: from two an hour to one per four hours, while a dropped item still
#: resurfaces within one working block.
REOFFER_INTERVAL_S = 14400

_BACKOFF_FACTOR = 2.0
_BACKOFF_CAP_MULTIPLIER = 10.0


def next_poll_interval(base_interval: int, quiet_streak: int) -> int:
    """harmonic-forge#638 AC1/AC2/AC3: the next sleep, given how many
    CONSECUTIVE quiet cycles (no stdout lines) have just happened.

    AC1 -- exponential backoff, capped: `quiet_streak == 0` (the cycle that
    just found something, or the very first cycle) returns `base_interval`
    unchanged; each further quiet cycle roughly doubles it, up to
    `base_interval * _BACKOFF_CAP_MULTIPLIER`.

    AC2 -- this function cannot express "stop polling". Its return is
    always a positive, finite number of seconds -- there is no input, quiet
    for however long, that produces anything else. The belt's `while True:`
    loop calls `time.sleep()` on this return unconditionally; nothing here
    or in the caller ever branches to not sleep-and-continue.

    AC3 -- the cap is `base_interval * _BACKOFF_CAP_MULTIPLIER`, not a fixed
    number, so Lane 3's 60s base still backs off to a lower ceiling (600s)
    than the sweep's 600s base (6000s) -- the SAME relative urgency the
    armed intervals already encode is preserved at every backoff level, not
    just at the base.
    """
    if quiet_streak <= 0:
        return base_interval
    cap = base_interval * _BACKOFF_CAP_MULTIPLIER
    # AC2's own guarantee, made structural rather than asserted: `streak`
    # here is capped by the number of doublings that could possibly matter
    # (beyond this, `_BACKOFF_FACTOR ** streak` has already exceeded `cap`
    # for any realistic base/cap pair) -- a genuinely unbounded quiet run
    # (hours, days) must not compute `2.0 ** 10_000` and overflow, which is
    # exactly the "stop working" failure this AC exists to rule out.
    capped_exponent = min(quiet_streak, 32)
    return int(min(base_interval * (_BACKOFF_FACTOR ** capped_exponent), cap))


#: harmonic-forge#680. A deadline the loop will not schedule past, and a
#: reserve so the last poll happens INSIDE the window rather than racing the
#: kill.
_FINAL_POLL_RESERVE_S = 30


def sleep_before_next_poll(
    base_interval: int,
    quiet_streak: int,
    deadline: float | None,
    now: float,
) -> int | None:
    """Seconds to sleep, or `None` meaning "the window is over, stop".

    harmonic-forge#680. Two things the old `time.sleep(next_poll_interval(...))`
    could not do, and both caused a real miss:

    **1. The sleep never exceeds `base_interval` (NC1).** AC1 requires a post
    made at ANY point in the window to be emitted within one base interval.
    The first doubling already breaks that: at a 300s base, a post landing
    just after a poll that then sleeps 600s waits ~599s against a 300s bound.
    There is no cap value and no deadline logic that satisfies both — at a
    300s base with a 300s latency bound the backoff has zero headroom. So the
    backoff is not merely capped lower, it is not applied to the sleep at all.

    `next_poll_interval` is deliberately KEPT and still tested: its AC2
    property ("cannot express 'stop polling'") is worth preserving as an
    invariant, and a future lane armed at a longer base could use it with
    headroom. It is simply not what decides this sleep.

    **2. The loop cannot schedule past its own death.** The Monitor kills the
    process at a fixed lifetime; the old loop happily slept 1200s starting at
    t=600s in an 1800s container, so the third poll never ran and the belt was
    blind for the last ~20 minutes of every quiet window. With a deadline in
    hand that is structurally impossible: the sleep is clamped to the time
    remaining, and when there is not enough left for another poll the loop
    stops rather than sleeping into the kill.

    `deadline is None` (a belt started by hand, or an older invocation) keeps
    the previous unbounded behaviour rather than crashing — but the canonical
    arming path always supplies it.
    """
    interval = max(1, int(base_interval))
    if deadline is None:
        return interval
    remaining = deadline - now
    if remaining <= _FINAL_POLL_RESERVE_S:
        return None
    return int(min(interval, remaining - _FINAL_POLL_RESERVE_S))


#: harmonic-forge#1890: how often the inter-poll sleep looks for a same-machine
#: post, and the least time between a poll's start and an early poll.
_NUDGE_CHECK_S = 5
_NUDGE_FLOOR_S = 30


#: The most a valid last_action file holds (`{"lane", "at"}` is ~40 bytes).
_NUDGE_MAX_BYTES = 4096


def _action_signature(path: Path) -> tuple[int, int, int] | None:
    """`(inode, mtime_ns, size)` of a lane's last_action file, or `None` (no
    action) unless it is a regular file holding a JSON object
    (harmonic-forge#1890).

    One non-blocking open, then `fstat`, a bounded read and the JSON check all
    on that one descriptor, so a FIFO or device never blocks or streams, and
    the type, size and body describe the same file. Any failure is `None`."""
    try:
        fd = os.open(path, os.O_RDONLY | os.O_NONBLOCK | getattr(os, "O_CLOEXEC", 0))
    except Exception:  # noqa: BLE001 -- no file, unreadable, no HOME
        return None
    try:
        info = os.fstat(fd)
        if not _stat.S_ISREG(info.st_mode):
            return None
        body = os.read(fd, _NUDGE_MAX_BYTES + 1)
        if len(body) > _NUDGE_MAX_BYTES or not isinstance(json.loads(body), dict):
            return None
        return (info.st_ino, info.st_mtime_ns, info.st_size)
    except Exception:  # noqa: BLE001 -- unreadable, not JSON
        return None
    finally:
        os.close(fd)


def _nudge_signatures(digits: list[str], *, path_of=None) -> dict[str, tuple[int, int, int] | None]:
    """Each watched lane's `_action_signature`: the baseline a poll records at
    its start. Empty when afk_toggle did not import and no `path_of` is given."""
    if _afk_toggle is None and path_of is None:
        return {}
    path_of = path_of or _afk_toggle.last_action_path
    out: dict[str, tuple[int, int, int] | None] = {}
    for digit in digits:
        try:
            out[digit] = _action_signature(path_of(digit))
        except Exception:  # noqa: BLE001 -- Path.home() can raise
            out[digit] = None
    return out


def _sleep_or_nudge(
    seconds: int,
    digits: list[str],
    baseline: dict[str, tuple[int, int, int] | None],
    floor_until: float,
    *,
    clock=None,
    sleeper=None,
    path_of=None,
    check_s: int = _NUDGE_CHECK_S,
) -> bool:
    """Sleep up to `seconds`; `True` means a watched lane posted on this machine,
    so poll early (harmonic-forge#1890).

    The signal is `afk_toggle.last_action_path(<digit>)`, which each lane posting
    tool writes right after a confirmed post. A post is a valid file whose
    `_action_signature` differs from `baseline`, recorded when the poll started;
    no file time is compared with the clock (sticky-wicket REFORGE,
    issuecomment-7656843613). An accelerator only: a missing, unreadable,
    non-regular, oversized or non-object file is no action, and with no action
    the sleep is exactly `seconds`, so `sleep_before_next_poll` still decides
    the schedule. `remaining` counts the steps slept. `clock` is monotonic, and
    nothing is checked before `floor_until`, which bounds a burst of posts (or a
    write without a post) to one early poll per floor."""
    # Resolved per call, so a test patching `time.sleep` patches this sleep too.
    clock = clock or time.monotonic
    sleeper = sleeper or time.sleep
    if _afk_toggle is None and path_of is None:
        sleeper(seconds)
        return False
    remaining = seconds
    while remaining > 0:
        step = min(check_s, remaining)
        sleeper(step)
        remaining -= step
        if clock() < floor_until:
            continue
        current = _nudge_signatures(digits, path_of=path_of)
        for digit in digits:
            signature = current.get(digit)
            if signature is not None and signature != baseline.get(digit):
                return True
    return False


def cycle_is_quiet(
    printed_anything: bool,
    queue: dict,
    mode: str | None,
    ok_repos: set[str],
    repos: list[str],
    comment_fetch_failed: bool,
) -> bool:
    """harmonic-forge#638 preclose findings 1/2: "did this cycle print a NEW
    line" is not the same signal as "there is currently no outstanding work" --
    dedup means a still-queued, unchanged item prints nothing, and a failed
    fetch also prints nothing. Both must block backoff, not be read as quiet.

    Finding 1 -- `queue_cycle` only emits a line on a queue-marker CHANGE, so
    real unpicked work sitting in `queue` unchanged across cycles would let
    the belt back off to 10x while it waits. `mode and queue` catches that:
    a non-empty queue in queue-for mode is never quiet, regardless
    of whether this cycle printed anything about it.

    Finding 1 (repo-fetch half) -- a repo that failed to report this cycle
    (`ok_repos` short of `repos`) must not be read as "nothing there either" --
    it's "unknown", and unknown must not read as quiet.

    Finding 2 -- `comment_watch_cycle`'s `fetch_failed` flag: "I do not know"
    must never read as "nothing found" for backoff purposes.
    """
    if printed_anything:
        return False
    if mode and queue:
        return False
    if mode and len(ok_repos) < len(repos):
        return False
    if comment_fetch_failed:
        return False
    return True


def _offer_superseded(repo: str, issue: int, entry: dict | None, lane: str,
                      now: "dt.datetime | None" = None) -> bool:
    """Whether the local candidate store already shows this offer stale
    (harmonic-forge#1141): the issue carries a live closed mark, or its newest
    classified post is a kind this lane is never offered AND is newer than the
    offer. Local reads only; a missing or unreadable file is never evidence."""
    try:
        if belt_candidates.closed_marked(repo, issue, now=now):
            return True
    except ValueError:  # e.g. UnicodeDecodeError: an unreadable file is not evidence
        return False
    path = belt_candidates._candidate_path(belt_candidates.DEFAULT_CANDIDATES_DIR, repo, issue)
    try:
        candidate = json.loads(path.read_text(encoding="utf-8"))
        posted = belt_candidates._parse_iso(candidate["posted_at"])
        offered = dt.datetime.fromisoformat(
            str((entry or {})["offered_at"]).replace("Z", "+00:00"))
    except (OSError, ValueError, KeyError, TypeError):
        return False
    try:
        kind = candidate.get("kind") if isinstance(candidate, dict) else None
        if not isinstance(kind, str) or not kind or kind in QUEUE_KINDS.get(lane, ()):
            return False  # an unclassified record proves nothing
        return posted > offered
    except TypeError:  # a naive offered_at cannot be ordered: not evidence
        return False


def queue_cycle(
    repos: list[str],
    lane: str,
    last_queue: dict[tuple[str, int], str],
    now: str,
    batch_state_path: Path | None = None,
    candidate_pairs: set[tuple[str, int]] | None = None,
    recorded_only: bool = False,
    store_read_at: "dt.datetime | None" = None,
    offers: "OfferState | None" = None,
    session: "tuple[int | None, int | None]" = (None, None),
    tick: "TickLog | None" = None,
    now_ts: float | None = None,
    recent_retracted: "set[tuple[str, int]] | None" = None,
) -> tuple[dict[tuple[str, int], str], list[str], set[str]]:
    """One `--queue-for` poll across every repo: `(queue, lines, ok_repos)`.

    harmonic-forge#1713 preclose 3: with `recent_retracted` (a set the caller
    owns), every retracted item whose offer record was written less than
    `REOFFER_INTERVAL_S` ago is added to it, read before the record is removed,
    so the caller can route that retraction as held: the lane was told about the
    item recently and may not have written its task entry yet.

    Extracted from `main()`'s loop by harmonic-forge#596's preclose finding.
    Every runtime behavior below was previously reachable only through the
    `while True:` loop, which no test calls -- so eight separate mutations of
    it (including reverting the repo-qualified key, and scanning only
    `repos[:1]`) left the suite fully green. Logic that cannot be called
    cannot be tested, and a guard suite that reads only doc text is not a
    substitute.

    Two properties this function exists to hold:

    - **Keys are `(repo, issue)`.** hrse#570 and harmonic-forge#570 both
      exist; a bare `int` key lets one evict the other.
    - **A repo whose fetch failed is not diffed.** `discover_queue`
      distinguishes "nothing queued" from "I do not know", and only the
      former may produce `left-queue-for-*`. Retracting a
      queued issue because a search hit a rate limit tells the lane the ball
      moved on when it did not.

    harmonic-forge#1007: with `offers` (the belt's persisted `OfferState`),
    a freshly discovered item is emitted unless the same lane `session`
    already got the same marker (same comment id and marker string) less
    than `REOFFER_INTERVAL_S` ago; a suppressed item counts into
    `tick.reoffer_suppressed` only when the in-process rule
    (`last_queue.get(key) == marker`) would not have blocked it, i.e. a
    cross-process re-offer saved (harmonic-forge#1015). Persisted entries are used ONLY for
    retraction -- never for the carry-forward, which reads `last_queue`
    alone (AC5a). Entries are recorded in memory here; the caller saves them
    only after printing (`deliver_queue_lines`).
    """
    #: harmonic-forge#686. The candidate set is now supplied by the caller
    #: from what it already holds, never discovered by a scan. `None` means
    #: "nothing in hand", which yields an empty queue rather than falling back
    #: to a search -- a silent fallback would reinstate the defect the moment
    #: a caller forgot the argument.
    candidate_pairs = candidate_pairs or set()
    if lane == "l1":
        #: harmonic-forge#1564: a recorded deferral has no worktree and no
        #: candidate entry, so it is a candidate source of its own.
        candidate_pairs = candidate_pairs | deferral_store.read_deferrals(repos)
    queue: dict[tuple[str, int], str] = {}
    ok_repos: set[str] = set()
    fresh_ids: dict[tuple[str, int], int | None] = {}
    checked_pairs: set[tuple[str, int]] = set()
    #: harmonic-forge#1564 preclose #12: pairs whose deferral this cycle
    #: discharged as closed or missing. Retracted whatever their repo's fetch
    #: did, because nothing will ever check them again.
    retired_pairs: set[tuple[str, int]] = set()
    #: harmonic-forge#1564 post-verdict #5: pairs read successfully in a repo
    #: whose other fetch failed. Each is retracted by its own read.
    read_pairs: set[tuple[str, int]] = set()
    _prune_batch(batch_state_path)
    for repo in repos:
        prior = {issue: last_queue[(r, issue)] for (r, issue) in last_queue if r == repo}
        checked: set[int] | None = {n for r, n in candidate_pairs if r == repo}
        ids: dict[int, int | None] = {}
        retired: set[int] = set()
        read: dict[int, str | None] = {}
        if offers is None:
            raw, fetch_ok = discover_queue(repo, lane, checked, store_read_at,
                                           retired_out=retired, read_out=read)
        else:
            raw, fetch_ok = discover_queue(repo, lane, checked, store_read_at,
                                           marker_ids=ids, retired_out=retired,
                                           read_out=read)
        retired_pairs.update((repo, n) for n in retired)
        found = dict(raw)
        if not fetch_ok:
            # The repo stays OUT of `ok_repos`, but retraction is per item
            # (harmonic-forge#1564 post-verdict #5): an issue whose own read
            # completed is decided by that read, queued or retracted, and only
            # an issue this cycle could not read carries forward untouched.
            unread = {i: m for i, m in prior.items() if i not in read}
            print(f"[watch_lane_posts]   {repo}: fetch failed -- carrying "
                  f"{len(unread)} previously-queued issue(s) forward, not retracting",
                  file=sys.stderr)
            for issue, marker in unread.items():
                if issue in retired:
                    continue
                if ((issue in checked  # `checked` is a set here (:3041)
                        and _READ_STATE.get((repo, issue)) in _TERMINAL_STATES)
                        or (issue not in checked
                            and (recorded_only
                                 or belt_candidates.closed_marked(repo, issue)))):
                    # harmonic-forge#1834: mirrors the success branch item by item;
                    # retired_pairs makes the retraction pass emit its line, since
                    # this repo is not in ok_repos. A checked issue is decided by this
                    # cycle's own read: `discover_queue` cleared its read state before
                    # the read, and a closed or missing state `_note_read_state`
                    # recorded is final for the tick (:1546, :1927). Such an issue
                    # lands in neither `read` nor `retired`, so it drops here. The
                    # closed mark is a cross-cycle signal that can disagree with this
                    # read either way, so only an unchecked issue drops on it or on
                    # `recorded_only`, as in the success branch's exits below.
                    retired_pairs.add((repo, issue))
                    continue
                queue[(repo, issue)] = marker
            for issue, marker in read.items():
                read_pairs.add((repo, issue))
                if marker is not None:
                    queue[(repo, issue)] = marker
                    fresh_ids[(repo, issue)] = ids.get(issue)
            continue
        ok_repos.add(repo)
        print(f"[watch_lane_posts]   {repo}: {len(found)} queued", file=sys.stderr)
        checked_pairs.update((repo, n) for n in (checked or ()))
        for issue, marker in found.items():
            queue[(repo, issue)] = marker
            fresh_ids[(repo, issue)] = ids.get(issue)
        if checked is not None:
            #: harmonic-forge#686 preclose finding 2. `checked` is the
            #: candidate set `discover_queue` actually inspected this cycle
            #: -- an issue in `prior` but NOT in `checked` was never looked
            #: at (its worktree is gone, or it was never named to `--issues`),
            #: not verified absent. Carrying it forward, same as the
            #: fetch-failed branch above, is what keeps a worktree
            #: disappearing from reading as "the ball moved on": only an
            #: issue this cycle actually checked and found unqueued may be
            #: retracted below.
            for issue, marker in prior.items():
                if issue not in checked and issue not in found:
                    #: harmonic-forge#691 preclose finding 2. The carry-
                    #: forward above exists because "not in `checked`" is
                    #: ambiguous for a worktree/`--issues`-derived candidate
                    #: set -- a worktree can silently drop out (branch
                    #: switch, removal) without the issue actually
                    #: resolving. That ambiguity does not exist for a belt
                    #: whose ENTIRE candidate set is `read_queue_candidates`
                    #: (`recorded_only=True`, set once at arm time): that
                    #: source re-reads the full candidates directory every
                    #: tick, so an issue's absence from it this tick IS the
                    #: decisive "this candidate is no longer queue-eligible"
                    #: signal (its file was overwritten with a
                    #: non-queue-relevant kind, pruned, or aged out) -- not
                    #: an artifact of a partial scan. Carrying it forward
                    #: anyway means a recorded candidate, once queued, never
                    #: leaves for the life of the process, and a genuine
                    #: SECOND post of the same kind later gets suppressed by
                    #: the dedup check below (identical marker still "in"
                    #: `last_queue`). Let it drop here instead; the
                    #: retraction pass below emits `left-queue-for-<lane>`
                    #: for it, same as any other genuinely-resolved issue.
                    if recorded_only:
                        continue
                    if belt_candidates.closed_marked(repo, issue):
                        # harmonic-forge#854 post-verdict: marked closed (it
                        # may have been, on a failed cycle that carried it
                        # forward), so it left the candidate set on purpose.
                        continue
                    queue[(repo, issue)] = marker
    if lane == "l1":
        #: harmonic-forge#1564 sticky-wicket fix (d): one rule for every
        #: carry-forward branch. A deferral item is derived from the store,
        #: re-read every tick, so one with no fresh read and no entry is stale
        #: whichever branch carried it; retracted like a closed deferral.
        for key in [k for k, m in queue.items() if m == DEFERRAL_MARKER
                    and k not in fresh_ids and deferral_store.deferral_entry(*k) is None]:
            del queue[key]
            retired_pairs.add(key)

    lines: list[str] = []
    when = time.time() if now_ts is None else now_ts
    for (repo, issue), marker in queue.items():
        key = (repo, issue)
        if offers is None or key not in fresh_ids:
            # No offer state, or carried forward without a fresh read: the
            # in-process rule, unchanged.
            if last_queue.get(key) == marker:
                continue
        else:
            if (session[0] is None or session[1] is None) \
                    and last_queue.get(key) == marker \
                    and (offers.get(key) or {}).get("comment_id") == fresh_ids[key]:
                # Session unknown: the persisted state never suppresses, so
                # fall back to the same-process dedup -- printed once per
                # process, not every tick. Keyed on (marker, comment id), the
                # identity `suppresses` uses: a new same-kind comment is a new
                # offer (harmonic-forge#1007 pass-2).
                continue
            if offers.suppresses(key, marker, fresh_ids[key], session, when,
                                REOFFER_INTERVAL_S):
                if tick is not None and last_queue.get(key) != marker:
                    tick.reoffer_suppressed += 1
                continue
            offers.record(key, marker, fresh_ids[key], session, when)
        lines.append(f"{repo}#{issue} queued-for-{lane} kind={marker}")
    retract = {k for k in set(last_queue) - set(queue) if k[0] in ok_repos}
    retract |= {k for k in retired_pairs | read_pairs if k in last_queue and k not in queue}
    if offers is not None:
        # AC5: an item an EARLIER process offered that has since cleared
        # retracts once. Only an item this cycle actually checked (or any
        # absent item on a recorded-only belt, where absence is decisive) --
        # an unchecked one is "unknown", the carry-forward's own rule, and
        # its entry simply ages out (AC5a).
        for key in offers.keys():
            if key in queue:
                continue
            if key in read_pairs:
                retract.add(key)
                continue
            if key[0] not in ok_repos:
                continue
            # harmonic-forge#1141: an unchecked offer the candidate store
            # already shows superseded retracts now, not after 14 days.
            if _offer_superseded(key[0], key[1], offers.get(key), lane):
                retract.add(key)
                continue
            if recorded_only or key in checked_pairs:
                retract.add(key)
    for repo, issue in retract:
        retraction = f"{repo}#{issue} left-queue-for-{lane}"
        if lane == "l1":
            # harmonic-forge#1393 (token-sinks T2): Lane 1 woken to be told its own queue
            # shrank is pure noise. stderr and the tick record carry it instead. Only
            # Lane 1's own: a `left-queue-for-l2` or `-l3` can withdraw authority a lane
            # may act on (`OWES`: spec, gate, sweep-missing, plan, implement, fix), so
            # those stay on stdout.
            print(retraction, file=sys.stderr)
            if tick is not None:
                tick.actions_taken.append(f"retraction-to-stderr {repo}#{issue}")
        else:
            lines.append(retraction)
        if offers is not None:
            if recent_retracted is not None and lane != "l1":
                # Read before the record is consumed (preclose 3): a malformed or
                # future-dated `offered_at` counts as recent, the waking direction.
                record = offers.get((repo, issue))
                offered = OfferState._ts((record or {}).get("offered_at")) if record else None
                if record is not None and (offered is None or when - offered < REOFFER_INTERVAL_S):
                    recent_retracted.add((repo, issue))
            offers.remove((repo, issue))

    # harmonic-forge#600 AC1. A belt event that lands during a live batch used
    # to arrive with nothing said about the batch at all, so a session either
    # acted on it (breaking the batch's scope) or dropped it (losing the work),
    # and neither outcome left a trace. This says the third thing: it is
    # queued, it is not covered, and here is the remedy.
    #
    # On STDERR, beside the rows and never inside them -- AC5 keeps the stdout
    # contract's three row shapes exactly as they were, because a Monitor
    # parses them. And through `belt_batch_view`, which reads the state file
    # and imports nothing from `tools/hooks/` -- AC4.
    notice = belt_batch_view.deferral_notice(
        belt_batch_view.live_batch_keys(state_path=batch_state_path),
        len(lines),
    )
    if notice is not None:
        print(notice, file=sys.stderr)

    return queue, lines, ok_repos


#: harmonic-forge#651 AC1. Canonical belt/sweep argv per LANE, enforced
#: verbatim in `main()` so every invocation path (Bash, Monitor, `subprocess`,
#: cron) hits the same gate -- a control living only in `SKILL.md` prose is
#: exactly what the 2026-09-14 incident routed around. Interval 300
#: throughout (harmonic-forge#650 companion sets the same floor for the `gh`
#: shim/hook). One entry per lane. Lane 3's second entry, its repo-wide
#: sweep, is the retired account-wide belt sweep (harmonic-forge#659):
#: it exhausted the shared REST budget twice on 2026-09-14. `tools/lane/
#: belt_plan.py` builds the Monitor command from this table -- never retype it.
#: Each lane's belt argv BEFORE its workspace is appended (harmonic-forge#917).
_BELT_ARGV: dict[str, list[str]] = {
    "1": ["--all-worktrees", "--account-repos", "vitalharmony,harmonicarchitect",
          "--queue-for", "l1", "--watch", "l2", "--watch", "l3",
          "--interval", "300",
          "--deadline-seconds", str(MONITOR_LIFETIME_S)],
    "2": ["--all-worktrees", "--account-repos", "vitalharmony,harmonicarchitect",
          "--queue-for", "l2", "--watch", "l1", "--interval", "300",
          "--deadline-seconds", str(MONITOR_LIFETIME_S)],
    "3": ["--queue-for", "l3", "--account-repos", "vitalharmony,harmonicarchitect",
          "--watch", "l1", "--interval", "300",
          "--deadline-seconds", str(MONITOR_LIFETIME_S)],
}


def _build_canonical_belts(workspaces: list[str]) -> dict[str, list[dict[str, Any]]]:
    """One entry per lane per workspace (harmonic-forge#917), in sorted workspace order.

    Each entry is the lane's argv plus `--workspace <ws>`, with its own lock, so the
    exact-argv matcher below needs no special case and two workspaces' belts for one
    lane run side by side instead of contending for one machine-wide lock.
    """
    belts: dict[str, list[dict[str, Any]]] = {}
    for lane, argv in _BELT_ARGV.items():
        entries = [{"argv": [*argv, "--workspace", ws],
                    "lock": f"belt-lane{lane}-{ws}.lock",
                    "workspace": ws}
                   for ws in workspaces]
        # harmonic-forge#1199: one repo-scoped entry per repo in each
        # workspace, after every unscoped entry (which stay byte-identical).
        # A scoped belt has its own lock and holds the workspace lock shared,
        # so it excludes the unscoped belt for the same lane and workspace.
        for ws in workspaces:
            for repo in _workspace_repos(ws):
                owner, name = repo.split("/", 1)
                entries.append({"argv": [*argv, "--workspace", ws, "--scope-repo", repo],
                                "lock": f"belt-lane{lane}-{ws}~{owner}__{name}.lock",
                                "workspace": ws, "repo": repo,
                                "workspace_lock": f"belt-lane{lane}-{ws}.lock"})
        belts[lane] = entries
    return belts


def _workspace_repos(workspace: str) -> list[str]:
    """Every onboarded repo in `workspace`, on the canonical belts' accounts."""
    try:
        return manifest_repos(_BELT_ARGV["1"][_BELT_ARGV["1"].index("--account-repos") + 1],
                              workspace)
    except Exception:  # noqa: BLE001 -- a table build never fails a belt; no scoped entries
        return []


CANONICAL_BELTS: dict[str, list[dict[str, Any]]] = _build_canonical_belts(manifest_workspaces())


def _build_plugin_belts(canonical: dict[str, list[dict[str, Any]]]) -> dict[str, list[dict[str, Any]]]:
    """harmonic-forge#1746: the belts the lane plugin's monitor runs, one per
    `CANONICAL_BELTS` entry: the same argv without `--deadline-seconds <n>`
    (a plugin monitor has no deadline, so the watcher must not end itself),
    and the same `lock`/`workspace_lock`, so a plugin belt and its harness
    fallback for one scope exclude each other. Kept out of `CANONICAL_BELTS`
    so that table's other readers (`belt_plan.monitor_command`, the arming
    hook) never see a second entry per scope; only the argv matcher reads it."""
    plugin: dict[str, list[dict[str, Any]]] = {}
    for lane, entries in canonical.items():
        plugin[lane] = []
        for entry in entries:
            argv = list(entry["argv"])
            at = argv.index("--deadline-seconds")
            del argv[at:at + 2]
            plugin[lane].append({**entry, "argv": argv, "plugin": True})
    return plugin


PLUGIN_BELTS: dict[str, list[dict[str, Any]]] = _build_plugin_belts(CANONICAL_BELTS)


#: Overridable in tests (`patch("watch_lane_posts.BELT_LOCK_DIR", tmp_path)`)
#: so a unit test never touches the operator's real cache directory.
BELT_LOCK_DIR = Path.home() / ".cache" / "harmonic-forge"


def _canonical_vars(parser: argparse.ArgumentParser, argv: list[str]) -> dict[str, Any]:
    ns = parser.parse_args(argv)
    d = vars(ns).copy()
    d["watch"] = sorted(d.get("watch") or [])
    return d


def _matching_canonical_entry(
    parser: argparse.ArgumentParser, args: argparse.Namespace, lane: str
) -> dict[str, Any] | None:
    actual = vars(args).copy()
    actual["watch"] = sorted(actual.get("watch") or [])
    # harmonic-forge#1746 (S3): a deadline-free `PLUGIN_BELTS` argv is accepted
    # only under the lane plugin's supervisor, which alone sets the variable.
    plugin = PLUGIN_BELTS.get(lane, []) if staleness_ff.plugin_mode() else []
    for entry in CANONICAL_BELTS.get(lane, []) + plugin:
        if actual == _canonical_vars(parser, entry["argv"]):
            return entry
    return None


def _session_workspace() -> str:
    """The workspace of the checkout this belt runs in (harmonic-forge#917).

    A Monitor runs in its session's directory. Raises `ManifestError` outside
    every onboarded checkout and its worktrees.
    """
    return workspace_for(os.getcwd())


def _enforce_canonical_belt(
    parser: argparse.ArgumentParser, args: argparse.Namespace
) -> dict[str, Any]:
    """harmonic-forge#651 AC1. `main()` has no one-shot or test mode -- every
    invocation reaches the `while True:` loop below -- so every invocation is
    gated here, with no exempt flag combination (pitch-inspection named
    change). Refuses unless `LANE` names 1/2/3 and the parsed arguments match
    that lane's table entry exactly (compared as parsed values, `watch`
    sorted, so `--interval=300`/`--int 300`/reordering can't slip past --
    `allow_abbrev=False` on the parser closes the abbreviation form)."""
    lane = os.environ.get("LANE")
    if lane not in CANONICAL_BELTS:
        parser.error(
            "belt/sweep mode requires LANE=1|2|3 in the environment "
            "(harmonic-forge#651) -- launch via lane1/lane2/lane3, don't set "
            "LANE inline")
    entry = _matching_canonical_entry(parser, args, lane)
    if entry is None:
        if staleness_ff.plugin_mode():
            # harmonic-forge#1746 (N4): a refusal is a restart only when the
            # checkout moved since the supervisor sampled it (a deploy between
            # that sample and this load, which a restart cures). At an unchanged
            # HEAD it is the exit 2 below, so a persistent refusal never spins.
            head, base = _checkout_head(), code_baseline()
            if head and base and head != base:
                _restart_on_new_code(f"the belt table refused this argv and the checkout "
                                     f"moved {base[:12]} -> {head[:12]}")
        canonical_cmds = "\n".join(
            "  " + " ".join(["watch_lane_posts.py", *e["argv"]])
            for e in CANONICAL_BELTS[lane]
        )
        parser.error(
            f"LANE={lane}'s arguments do not match its canonical command "
            f"(harmonic-forge#651) -- copy exactly:\n{canonical_cmds}")
    # harmonic-forge#917 preclose: the arming hook is not registered in every
    # consuming repo, so the watcher checks its own scope as well. A canonical
    # entry for ANOTHER workspace (copied from DESIGN.md, say) is refused here,
    # whichever session runs it.
    try:
        here = _session_workspace()
    except onboard_manifest.ManifestError as exc:
        parser.error(f"{exc} -- a belt runs from inside an onboarded checkout or one "
                     "of its worktrees (harmonic-forge#917)")
    if entry["workspace"] != here:
        parser.error(
            f"--workspace {entry['workspace']} is not this checkout's workspace "
            f"({here}); a belt watches only its own workspace (harmonic-forge#917). "
            "Run `python3 ~/harmonic-forge/tools/lane/belt_plan.py` for the right command.")
    if entry.get("repo") and entry["repo"] not in _workspace_repos(here):
        parser.error(f"--scope-repo {entry['repo']} is not a repo in workspace {here} "
                     "(harmonic-forge#1199)")
    return entry


def _proc_alive(pid: int) -> bool:
    if not pid:
        return False
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return False
    except PermissionError:
        return True
    except OSError:
        return False
    return True


def _process_start_time(pid: int | None) -> int | None:
    """Field 22 (starttime, clock ticks) of `/proc/<pid>/stat`, or None.
    Pairs with a pid so a reused pid is not mistaken for the same session
    (harmonic-forge#1007)."""
    if not pid:
        return None
    try:
        stat = Path(f"/proc/{pid}/stat").read_text()
        return int(stat.rsplit(")", 1)[1].split()[19])
    except (OSError, IndexError, ValueError):
        return None


def session_identity() -> tuple[int | None, int | None]:
    """`(pid, starttime)` of this belt's lane session; either may be None,
    which `OfferState` treats as a session mismatch (re-offer)."""
    pid = _nearest_session_pid()
    return pid, _process_start_time(pid)


def deliver_queue_lines(lines: list[str], offers: "OfferState | None") -> None:
    """Print and flush every queue line, THEN save the offer state
    (harmonic-forge#1007 AC4): a crash between the two re-offers, never
    loses."""
    for line in lines:
        print(line)
        sys.stdout.flush()
    if offers is not None:
        try:
            offers.save()
        except OSError as exc:
            # Never kill the belt over suppression state: the lines are
            # already out, and the next save retries (AC4).
            print(f"[belt] offer state save failed ({exc}); continuing",
                  file=sys.stderr)


def _nearest_session_pid(start_pid: int | None = None) -> int | None:
    """The nearest `claude`/`codex` ancestor of `start_pid` (default: this
    process) -- the "session" a belt lock holder belongs to, per
    pitch-inspection step 3. Best-effort via `/proc`; returns None if it
    can't be determined (non-Linux, sandboxed `/proc`, or no such ancestor),
    which callers treat as "unknown session" and fall back to the plain
    same-process duplicate check."""
    pid = start_pid or os.getpid()
    seen: set[int] = set()
    while pid and pid > 1 and pid not in seen:
        seen.add(pid)
        try:
            comm = Path(f"/proc/{pid}/comm").read_text().strip()
        except (OSError, ValueError):  # ValueError: a comm that is not UTF-8
            return None
        if comm in ("claude", "codex"):
            return pid
        try:
            status = Path(f"/proc/{pid}/status").read_text()
        except (OSError, ValueError):
            return None
        ppid = None
        for line in status.splitlines():
            if line.startswith("PPid:"):
                ppid = int(line.split(None, 1)[1])
                break
        if ppid is None:
            return None
        pid = ppid
    return None


def _parse_lock_holder(raw: str) -> dict[str, Any] | None:
    if not raw:
        return None
    try:
        data = json.loads(raw)
    except (json.JSONDecodeError, ValueError):
        return None
    return data if isinstance(data, dict) else None


def _acquire_belt_lock(lock_name: str, workspace_lock: str | None = None):
    """harmonic-forge#651 AC2. Exclusive, non-blocking `flock` on
    `BELT_LOCK_DIR/lock_name`, released automatically on process exit or
    crash (`flock` semantics -- no PID-file staleness window). On
    contention, resolved by pitch-inspection step 3's holder-liveness rule:

    - holder's session is dead: SIGTERM the holder pid, wait up to 5s,
      reclaim, and log the reclaim to stderr;
    - holder's session is alive and is the caller's own session (or session
      is unknown, the plain AC2 case): exit 4 silently on stdout -- a
      stderr line names the holder's pid/start time, but nothing is printed
      that would surface as a notification;
    - holder's session is alive and is a DIFFERENT session: print the
      refusal to STDOUT (so the arming session sees another session owns
      the belt), then exit 4.

    harmonic-forge#1199: a repo-scoped belt (`workspace_lock` given) first
    holds its workspace's lock SHARED, writing no holder record there, and then
    its own lock exclusively as above. An unscoped belt holds the workspace
    lock exclusively, so the two exclude each other (AC6). An unscoped arm
    refused by scoped holders (no holder record) never runs the reclaim: it
    names the scoped lock files and exits 4.

    Returns the open file handle(s); keep them referenced for the process
    lifetime so the lock is held.
    """
    BELT_LOCK_DIR.mkdir(parents=True, exist_ok=True)
    if workspace_lock is not None:
        shared = open(BELT_LOCK_DIR / workspace_lock, "a+")
        try:
            fcntl.flock(shared.fileno(), fcntl.LOCK_SH | fcntl.LOCK_NB)
        except BlockingIOError:
            shared.seek(0)
            holder = _parse_lock_holder(shared.read().strip()) or {}
            # An unscoped holder whose session is dead is reclaimed exactly as
            # the unscoped path reclaims one (pass-2 survivor 2): SIGTERM its
            # pid, then retry the shared lock for up to 5 s.
            if holder.get("session_pid") and not _proc_alive(holder["session_pid"]):
                if holder.get("pid"):
                    try:
                        os.kill(holder["pid"], signal.SIGTERM)
                    except (ProcessLookupError, PermissionError):
                        pass
                deadline = time.time() + 5
                while time.time() < deadline:
                    try:
                        fcntl.flock(shared.fileno(), fcntl.LOCK_SH | fcntl.LOCK_NB)
                        break
                    except BlockingIOError:
                        time.sleep(0.2)
                else:
                    print(f"[watch_lane_posts] belt lock {workspace_lock}: holder pid "
                          f"{holder.get('pid')} would not release after SIGTERM -- exiting",
                          file=sys.stderr)
                    sys.exit(4)
                print(f"[watch_lane_posts] belt lock {workspace_lock}: prior holder's session "
                      f"(pid {holder['session_pid']}) was dead -- reclaimed", file=sys.stderr)
                shared.seek(0)
                shared.truncate()
                shared.flush()
                return shared, _acquire_belt_lock(lock_name)
            print(f"belt already running for lock {workspace_lock} (pid "
                  f"{holder.get('pid')} since {holder.get('start')}, session "
                  f"{holder.get('session_pid')}): the unscoped belt for this lane and "
                  "workspace excludes a repo-scoped one (harmonic-forge#1199)")
            sys.exit(4)
        # No exclusive holder can exist while this shared lock is held, so any
        # record in the file is a past unscoped belt's: clear it, so a later
        # unscoped arm sees "no holder" and refuses rather than reclaiming.
        shared.seek(0)
        shared.truncate()
        shared.flush()
        return shared, _acquire_belt_lock(lock_name)
    path = BELT_LOCK_DIR / lock_name
    fh = open(path, "a+")
    try:
        fcntl.flock(fh.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
    except BlockingIOError:
        fh.seek(0)
        holder = _parse_lock_holder(fh.read().strip())
        my_session = _nearest_session_pid()
        holder_pid = holder.get("pid") if holder else None
        holder_start = holder.get("start") if holder else None
        holder_session = holder.get("session_pid") if holder else None

        scoped = sorted(BELT_LOCK_DIR.glob(f"{Path(lock_name).stem}~*.lock"))
        if holder is None and scoped:
            # harmonic-forge#1199 AC6: repo-scoped belts hold this lock shared
            # and leave no holder record -- never reclaim, never SIGTERM.
            # AC6: never SIGTERM a scoped holder from here; name each one and
            # whether its session is dead, so an orphan is never silent.
            def _who(path: Path) -> str:
                rec = _parse_lock_holder(path.read_text().strip()) if path.exists() else None
                if not rec:
                    return path.name
                dead = rec.get("session_pid") and not _proc_alive(rec["session_pid"])
                return f"{path.name} pid {rec.get('pid')}" + (" (session dead: stop it)" if dead else "")
            print(f"belt lock {lock_name} is held by repo-scoped belt(s) "
                  f"({', '.join(_who(p) for p in scoped)}); the unscoped belt for this "
                  "lane and workspace cannot run beside them (harmonic-forge#1199)")
            sys.exit(4)
        if holder_session and not _proc_alive(holder_session):
            if holder_pid:
                try:
                    os.kill(holder_pid, signal.SIGTERM)
                except (ProcessLookupError, PermissionError):
                    pass
            deadline = time.time() + 5
            reclaimed = False
            while time.time() < deadline:
                try:
                    fcntl.flock(fh.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
                    reclaimed = True
                    break
                except BlockingIOError:
                    time.sleep(0.2)
            if not reclaimed:
                print(f"[watch_lane_posts] belt lock {lock_name}: holder pid "
                      f"{holder_pid} would not release after SIGTERM -- "
                      "exiting", file=sys.stderr)
                sys.exit(4)
            print(f"[watch_lane_posts] belt lock {lock_name}: prior holder's "
                  f"session (pid {holder_session}) was dead -- reclaimed "
                  f"from pid {holder_pid}", file=sys.stderr)
        elif holder_session and my_session and holder_session != my_session:
            print(f"belt already running for lock {lock_name} (pid "
                  f"{holder_pid} since {holder_start}, session "
                  f"{holder_session}); this duplicate exits by design -- "
                  "another session owns this belt")
            sys.exit(4)
        else:
            print(f"belt already running for lock {lock_name} (pid "
                  f"{holder_pid} since {holder_start}); this duplicate exits "
                  "by design", file=sys.stderr)
            sys.exit(4)
    fh.seek(0)
    fh.truncate()
    fh.write(json.dumps({
        "pid": os.getpid(),
        "start": _now(),
        "session_pid": _nearest_session_pid(),
    }))
    fh.flush()
    return fh


def current_session_id() -> str:
    """This lane session's Claude Code session id (`CLAUDE_CODE_SESSION_ID`),
    or "" when unknown. The same value `tasklist_owed.session_id` reads."""
    return (os.environ.get("CLAUDE_CODE_SESSION_ID") or "").strip()


#: harmonic-forge#1713 AC2: the two line kinds the task-list rule governs.
#: `queue_cycle` writes the first; `branch_ahead_without_completion` writes the
#: second in every shape `_since_completion` returns, and `main()` routes that
#: function's output by kind (`kind=BRANCH_AHEAD`), not by this pattern, so a
#: new wording there can only ever stream (preclose 1). The pattern serves a
#: caller that passes no kind.
_LEFT_QUEUE_LINE_RE = re.compile(r"^(?P<repo>\S+)#(?P<issue>\d+) left-queue-for-l[123]$")
_BRANCH_AHEAD_LINE_RE = re.compile(
    r"^(?P<repo>\S+)#(?P<issue>\d+) branch \S+ (?:is \d+ commits? ahead of origin/main "
    r"with no completion posted|has (?:\d+ commits? after|rework since) its last completion)$")
_ISSUE_PREFIX_RE = re.compile(r"^(?P<repo>\S+)#(?P<issue>\d+) ")
_OWNER_LANE_RE = re.compile(r"^(?:lane|l)([123])$", re.IGNORECASE)
#: The `kind` `route_owed_lines` takes for `branch_ahead_lines`' output.
BRANCH_AHEAD = "branch-ahead"

#: harmonic-forge#1713 preclose 7: Claude Code's per-process session record,
#: `<pid>.json` holding `pid` and `sessionId`.
CLAUDE_SESSIONS_DIR = Path.home() / ".claude" / "sessions"


def verified_session_id() -> str | None:
    """The lane session whose task list a run may judge AC2 against, or None.

    harmonic-forge#1713 preclose 7. A belt process inherits
    `CLAUDE_CODE_SESSION_ID` once, at launch, and a `/clear` moves the
    conversation to a new session id under the same `claude` process, so the
    launch id can name a task directory (`~/.claude/tasks/<launch id>`) that
    still exists but is no longer the lane's list. Mechanism: the nearest
    `claude` ancestor's own session record (`CLAUDE_SESSIONS_DIR/<pid>.json`),
    which Claude Code rewrites with the current `sessionId` when the session
    changes (checked live: a running process's record names a transcript begun
    hours after the process started). The launch id is used only while that
    record names it. A missing ancestor, a missing, unparseable or foreign
    record, or a record naming another session returns None, which the caller
    reads as an unreadable list and streams (AC2: fail toward waking). Read on
    every routing call, so a `/clear` mid-run takes effect at the next poll."""
    launch = current_session_id()
    if not launch:
        return None
    pid = _nearest_session_pid()
    if pid is None:
        return None
    try:
        record = json.loads((CLAUDE_SESSIONS_DIR / f"{pid}.json").read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None
    if not isinstance(record, dict) or record.get("pid") != pid:
        return None
    return launch if str(record.get("sessionId") or "") == launch else None


def _session_task_entries(session: str | None = None) -> list[dict] | None:
    """The lane session's task entries through `tasklist_owed`'s own reader, or
    None when they cannot be judged: no module, no verified current session
    (`verified_session_id`, used when `session` is None), no store
    (`task_store` -> None: no session id, or a shared list), or any read error."""
    if _tasklist_owed is None:
        return None
    try:
        sid = verified_session_id() if session is None else session
        if not sid:
            return None
        store, _why = _tasklist_owed.task_store(sid)
        if store is None:
            return None
        return _tasklist_owed.read_entries(store.name, store.parent)
    except Exception:  # noqa: BLE001 -- unreadable streams the line (AC2)
        return None


def _owner_lane(entry: dict) -> str | None:
    metadata = entry.get("metadata")
    owner = metadata.get("owner") if isinstance(metadata, dict) else None
    match = _OWNER_LANE_RE.match(str(owner or "").strip())
    return match.group(1) if match else None


def line_streams(line: str, lane: str, entries: list[dict] | None,
                 kind: str | None = None,
                 held: "set[tuple[str, int]] | frozenset" = frozenset()) -> bool:
    """harmonic-forge#1713 AC2/AC3: whether one stdout line reaches the stream.

    Only two line kinds are judged. A branch-ahead line is judged in every
    lane; a left-queue line only in Lanes 2 and 3, since Lane 1's retractions
    already go to stderr upstream (harmonic-forge#1393; epoch-2 pass-1 #1:
    that reason never covered Lane 1's branch-ahead lines). A
    `left-queue-for-<lane>` line streams when `entries` holds an open entry for
    its issue, or when its `(repo, issue)` is in `held` (offered recently, so
    the lane may not have written its entry yet: preclose 3); a branch-ahead
    line when an open entry for it names another lane as `metadata.owner` (`l1`
    and `lane1` alike). `kind=BRANCH_AHEAD` marks the line a branch-ahead line
    whatever its wording. Never filtered: any other line (`queued-for-*`,
    comment-watch, `afk-idle-cutoff`), any line for an issue with an
    `in_progress` entry, and any line when `entries` is None (unreadable) or its
    key cannot be resolved."""
    digit = re.fullmatch(r"[lL]?([123])", (lane or "").strip())
    if not digit or entries is None or _tasklist_owed is None:
        return True
    if kind == BRANCH_AHEAD:
        left = None
        match = _ISSUE_PREFIX_RE.match(line)
    else:
        left = _LEFT_QUEUE_LINE_RE.match(line)
        match = left or _BRANCH_AHEAD_LINE_RE.match(line)
    if match is None or (left and digit.group(1) == "1"):
        return True
    if left and (match.group("repo"), int(match.group("issue"))) in held:
        return True
    try:
        key = _tasklist_owed.key_for(match.group("repo"), int(match.group("issue")))
        held = _tasklist_owed.open_entries(entries, key) if key else None
    except Exception:  # noqa: BLE001 -- cannot judge: stream
        return True
    if held is None:
        return True
    if any(e.get("status") == "in_progress" for e in held):
        return True
    if left:
        return bool(held)
    return any(_owner_lane(e) not in (None, digit.group(1)) for e in held)


def route_owed_lines(lines: list[str], lane: str, tick: "TickLog | None" = None,
                     session: str | None = None, kind: str | None = None,
                     held: "set[tuple[str, int]] | frozenset" = frozenset()) -> list[str]:
    """The lines that stream; every other line goes to stderr and the tick
    record (harmonic-forge#1713 AC2). The task
    list is read once per call, and only when a governed line is present; with
    `session` None it is the verified current session's (`verified_session_id`).
    `kind` and `held` are `line_streams`'.

    The first-arm `PRIMED` line is never routed here: it names owed markers
    (harmonic-forge#697 AC4), so it reaches stdout as on main (pitch-inspection
    of the epoch-2 scope cut; epoch-0 pass-2 #7 objected only under the dropped
    one-shot watcher)."""
    if not lines:
        return []
    if kind != BRANCH_AHEAD and not any(
            _LEFT_QUEUE_LINE_RE.match(text) or _BRANCH_AHEAD_LINE_RE.match(text) for text in lines):
        return list(lines)
    entries = _session_task_entries(session)
    streamed: list[str] = []
    for line in lines:
        if line_streams(line, lane, entries, kind=kind, held=held):
            streamed.append(line)
            continue
        print(f"[watch_lane_posts] to log, no owed task entry: {line}", file=sys.stderr)
        if tick is not None:
            tick.actions_taken.append(f"line-to-log {line.split(' ', 1)[0]}")
    return streamed


def _check_git_staleness(
    parser: argparse.ArgumentParser, script_dir: Path | None = None
) -> None:
    """harmonic-forge#651 AC3. Local-git-only, no REST budget cost: fetch the
    remote-tracking ref (`git fetch --quiet origin main`), then refuse belt
    mode if HEAD is behind it. Fails OPEN (warns, continues) on any git
    error -- a broken git invocation must not become a second way to
    silently disable every lane's belt.

    `script_dir` defaults to this module's own directory; tests pass a
    throwaway repo instead of touching the real harmonic-forge checkout."""
    script_dir = script_dir or Path(__file__).resolve().parent
    try:
        root_proc = subprocess.run(
            ["git", "-C", str(script_dir), "rev-parse", "--show-toplevel"],
            capture_output=True, text=True, timeout=7)
        if root_proc.returncode != 0:
            raise RuntimeError(root_proc.stderr.strip())
        repo_root = root_proc.stdout.strip()
        subprocess.run(["git", "-C", repo_root, "fetch", "--quiet", "origin", "main"],
                       capture_output=True, text=True, timeout=15)
        head = subprocess.run(["git", "-C", repo_root, "rev-parse", "HEAD"],
                              capture_output=True, text=True, timeout=7).stdout.strip()
        remote = subprocess.run(["git", "-C", repo_root, "rev-parse", "origin/main"],
                                capture_output=True, text=True, timeout=7).stdout.strip()
        count_proc = subprocess.run(
            ["git", "-C", repo_root, "rev-list", "--count", "HEAD..origin/main"],
            capture_output=True, text=True, timeout=7)
        if count_proc.returncode != 0:
            raise RuntimeError(count_proc.stderr.strip())
        behind = int(count_proc.stdout.strip())
    except Exception as exc:  # fail open, deliberately broad
        print(f"[watch_lane_posts] staleness check failed ({exc}) -- "
              "continuing (fail-open)", file=sys.stderr)
        return
    if behind > 0:
        # harmonic-forge#1075: clean, on main, strictly behind -> fast-forward
        # and re-exec (does not return; under the plugin's supervisor it exits 75
        # instead, harmonic-forge#1746); otherwise refuse, naming the state.
        try:
            reason = staleness_ff.fast_forward_or_reason(repo_root, head)
        except (subprocess.SubprocessError, OSError) as exc:  # fail open, as above
            print(f"[watch_lane_posts] fast-forward check failed ({exc}) -- "
                  "continuing (fail-open)", file=sys.stderr)
            return
        parser.error(
            f"~/harmonic-forge is {behind} commit(s) behind origin/main "
            f"(HEAD={head[:12]}, origin/main={remote[:12]}) and {reason} -- "
            "relaunch via lane1/lane2/lane3 to pick up the pull (harmonic-forge#651)")


#: harmonic-forge#1746 (operator D16a): a deadline-free belt (the plugin
#: monitor's) runs one process for the whole session, where a harness belt
#: re-ran `_check_git_staleness` at every 30-minute re-arm. It re-runs that check
#: every this-many polls (30 minutes at the 300 s base) instead.
STALENESS_EVERY_POLLS = 6


def _checkout_head(script_dir: Path | None = None) -> str | None:
    """The forge checkout's HEAD, local git only; None on any git failure."""
    script_dir = script_dir or Path(__file__).resolve().parent
    try:
        proc = subprocess.run(["git", "-C", str(script_dir), "rev-parse", "HEAD"],
                              capture_output=True, text=True, timeout=7)
    except (subprocess.SubprocessError, OSError):
        return None
    return proc.stdout.strip() or None if proc.returncode == 0 else None


#: harmonic-forge#1746 (S2): the HEAD the plugin's supervisor sampled from the
#: same checkout `_checkout_head` reads, exported before each start.
CODE_HEAD_ENV = "BELT_CODE_HEAD"


def code_baseline(script_dir: Path | None = None) -> str | None:
    """The code-pickup baseline: `BELT_CODE_HEAD`, set before Python loaded. A
    missing value is re-sampled here, with a stderr note, and kept in the
    environment so every later read sees the same one; it never disables the
    pickup."""
    head = (os.environ.get(CODE_HEAD_ENV) or "").strip()
    if head:
        return head
    head = _checkout_head(script_dir)
    print(f"[watch_lane_posts] {CODE_HEAD_ENV} is not set; re-sampled the checkout "
          f"HEAD ({(head or 'unknown')[:12]}) as the code-pickup baseline "
          "(harmonic-forge#1746)", file=sys.stderr)
    if head:
        os.environ[CODE_HEAD_ENV] = head
    return head


def _restart_on_new_code(why: str) -> None:
    """Exit 75: the plugin's supervisor restarts the belt through `belt_plan.py
    --exec-plugin-monitor`, which resolves it from the code now on disk
    (harmonic-forge#1746). Never an exec, so no argv is replayed."""
    print(f"[watch_lane_posts] {why}; exit {staleness_ff.RESTART_EXIT} for the "
          "supervisor to restart on the deployed code (harmonic-forge#1746)", file=sys.stderr)
    sys.stdout.flush()
    sys.stderr.flush()
    sys.exit(staleness_ff.RESTART_EXIT)


def pick_up_deployed_code(parser: argparse.ArgumentParser, baseline: str | None,
                          polls: int, script_dir: Path | None = None) -> None:
    """harmonic-forge#1746 (D16a). Called after each poll of the plugin belt.
    Every `STALENESS_EVERY_POLLS` polls it runs the startup staleness check,
    which fetches and, when behind, fast-forwards and exits 75 (in
    `staleness_ff._reexec`), or refuses as at startup. On every poll, a checkout
    HEAD that differs from `baseline` (a deploy fast-forwarded it) exits 75. A
    git failure fails open.

    epoch-2 (cross-family): a missing baseline (no `BELT_CODE_HEAD` and a failed
    startup re-sample) is re-sampled on every later poll until one read
    succeeds, kept in the environment like `code_baseline`'s, so one failed read
    never switches the pickup off for the process's life."""
    if polls % STALENESS_EVERY_POLLS == 0:
        _check_git_staleness(parser, script_dir)
    baseline = baseline or (os.environ.get(CODE_HEAD_ENV) or "").strip() or None
    head = _checkout_head(script_dir)
    if not baseline:
        if head:
            os.environ[CODE_HEAD_ENV] = head
            print(f"[watch_lane_posts] code-pickup baseline re-sampled at poll {polls} "
                  f"({head[:12]}) (harmonic-forge#1746)", file=sys.stderr)
        return
    if head and head != baseline:
        _restart_on_new_code(f"checkout moved {baseline[:12]} -> {head[:12]}")


def _build_parser() -> argparse.ArgumentParser:
    """Split out of `main()` (harmonic-forge#651) so `CANONICAL_BELTS`
    enforcement -- both at runtime (`_enforce_canonical_belt`) and in
    `test_belt_skill_matches_table.py`'s doc-sync check -- normalizes a
    canonical or extracted command through the EXACT SAME parser `main()`
    runs, never a second hand-built one that could quietly drift from it."""
    parser = argparse.ArgumentParser(description=__doc__,
                                     formatter_class=argparse.RawDescriptionHelpFormatter,
                                     allow_abbrev=False)
    parser.add_argument("--worktrees", nargs="+", default=[],
                        help="worktree path(s) -- (repo, issue) re-derived from each one's "
                             "CURRENT branch every poll cycle, so this follows a lane across "
                             "issues with zero reconfiguration")
    parser.add_argument("--all-worktrees", nargs="*", metavar="REPO_ROOT",
                        default=None,
                        help="enumerate every live worktree of each named repo via `git "
                             "worktree list` and watch all of them -- harmonic-forge#590. "
                             "A hardcoded --worktrees list goes stale the moment an "
                             "ephemeral ~/Harmonic_Projects/.worktrees/<repo>-<issue>-impl worktree is created or "
                             "removed, and a narrowed belt is silent, not loud. `git "
                             "worktree list` sees ONE repository, so name a path in each "
                             "repo the belt should span -- that is what lets one belt cover "
                             "hrse and harmonic-forge, and naming them makes the command "
                             "correct from any directory (harmonic-forge#594). With no "
                             "paths, enumerates the repo containing CWD.")
    parser.add_argument("--account-repos", metavar="ACCOUNT",
                        help="derive the repo set from projects.toml, the onboarded-repo "
                             "manifest, for ACCOUNT -- R-0122 and this protocol's design "
                             "note both "
                             "require the set to be DERIVED, not hand-maintained, so a "
                             "new repo is covered with no edit and an archived one drops "
                             "out. Feeds --queue-for (as repos) and --all-worktrees (as "
                             "roots, via each repo's checkout under --checkout-dir). "
                             "Fails hard if the list cannot be fetched: an empty repo set "
                             "reads as 'no work anywhere'.")
    parser.add_argument("--workspace", metavar="NAME", default=None,
                        help="restrict --all-worktrees and --account-repos to the "
                             "projects.toml projects in this workspace (harmonic-forge#917). "
                             "Every canonical belt carries one; belt_plan.py resolves it from "
                             "the session's checkout.")
    parser.add_argument("--scope-repo", metavar="OWNER/REPO", default=None,
                        help="narrow --account-repos/--all-worktrees to this one repo "
                             "(harmonic-forge#1199). Unlike --repo, a filter, never a union.")
    parser.add_argument("--repo", action="append", metavar="OWNER/REPO",
                        help="owner/repo for a manual --issues override, or the repo(s) "
                             "--queue-for scans. Repeatable: a lane carries work in hrse "
                             "AND harmonic-forge, and a belt that scans one of them is a "
                             "half-belt (harmonic-forge#596).")
    parser.add_argument("--issues", type=int, nargs="+", default=[],
                        help="issue numbers to poll, paired with --repo (static, not "
                             "re-derived) -- for watching an issue with no worktree")
    parser.add_argument("--queue-for", choices=sorted(QUEUE_KINDS), default=None,
                        help="repo-wide: find ANY open issue currently queued to this lane "
                             "(paired with --repo/--account-repos), no worktree or issue "
                             "number needed. BOUNDED for every lane, including l1 since "
                             "harmonic-forge#618: an issue queues only when its newest "
                             "classified comment is of a kind in QUEUE_KINDS[lane] AND was "
                             "posted by a lane in QUEUE_POSTERS[lane]. The unbounded "
                             "newest-marker sweep is the retired account-wide belt "
                             "sweep (harmonic-forge#640/#659).")
    parser.add_argument("--watch", action="append", default=[],
                        choices=["l1", "l2", "l3"],
                        help="lane whose posts to surface on watched issues -- l1, l2, "
                             "and/or l3 (repeatable). Not required when only --queue-for "
                             "is used -- queue entry/exit is its own event.")
    parser.add_argument("--interval", type=int, default=30, help="poll interval, seconds")
    parser.add_argument("--deadline-seconds", type=int, default=None,
                        help="the container lifetime this belt runs inside "
                             "(harmonic-forge#680). The loop never schedules a "
                             "sleep that ends after it, and stops rather than "
                             "sleeping into the kill. Supplied by belt_plan.py "
                             "from MONITOR_TIMEOUT_MS, so the deadline and the "
                             "Monitor's own timeout are one number, not two "
                             "that must agree. Omitted means unbounded, the "
                             "pre-#680 behaviour.")
    parser.add_argument("--account", default=None,
                        help="gh-as account slot every call is scoped to "
                             f"(default: the account registered for --repo in projects.toml, "
                             f"else {_ACCOUNT}). Its identity is asserted "
                             "before polling: a slot authenticating as someone "
                             "else refuses loudly rather than returning empty, "
                             "because empty reads as 'no new work'.")
    return parser


def _account_for_repo_arg(repos, account_repos: str | None = None) -> str | None:
    """The account this belt polls as, from `--account-repos` or `--repo` (harmonic-forge#804).

    Without this a `--repo harmonicarchitect/...` run polled as the process-wide default
    `vitalharmony`, every call 404ed, and the belt read that as "no new work".

    `--account-repos` IS an account name. `--repo` is repeatable (`action="append"`), so
    `repos` is a list, or None; a bare string is accepted too. `_ACCOUNT` is one process-wide
    value, so a `--repo` set that spans accounts cannot be polled by one belt and is
    refused rather than silently polled as one of them. None means "fall back".
    """
    if account_repos:
        return account_repos.split(",")[0].strip()  # the default; each repo resolves its own
    if not repos:
        return None
    if isinstance(repos, str):
        repos = [repos]
    onboard = str(Path(__file__).resolve().parents[1] / "onboard")
    if onboard not in sys.path:
        sys.path.insert(0, onboard)
    from manifest import ManifestError  # noqa: PLC0415
    from manifest_identity import account_for  # noqa: PLC0415
    accounts = set()
    for repo in repos:
        try:
            accounts.add(account_for(repo))
        except ManifestError:
            continue
    if len(accounts) > 1:
        raise SystemExit(
            f"--repo spans accounts {sorted(accounts)}: one belt polls as one account. "
            "Run one belt per account, or name one with --account.")
    return next(iter(accounts), None)


def _verified_accounts(account_repos: str, primary: str) -> tuple[list[str], list[tuple[str, str]]]:
    """`(verified accounts, [(skipped account, reason)])` for a comma-separated `--account-repos`.

    The primary account was already asserted, so a failure there refuses to start. Every OTHER
    account is asserted here and, if its slot is missing or authenticates as someone else, is
    left out with a loud warning: one dead slot must not take the whole belt down, and an empty
    poll from a wrong login must not read as "no new work" (harmonic-forge#820).
    """
    verified: list[str] = []
    skipped: list[tuple[str, str]] = []
    for account in (a.strip() for a in account_repos.split(",")):
        if not account or account in verified:
            continue
        if account == primary:
            verified.append(account)
            continue
        try:
            assert_identity(account)
            verified.append(account)
        except IdentityMismatch as exc:
            skipped.append((account, str(exc)))
    return verified, skipped


#: Set once `announce_dropped_accounts` has printed, so the line is once per process.
_DROPPED_ACCOUNTS_ANNOUNCED = False


def announce_dropped_accounts(accounts: list[str]) -> bool:
    """epoch-2 (cross-family): one stdout line naming the secondary accounts
    this belt left out, once per process. The stderr WARNING alone reached only
    the plugin belt's log, so a transient identity failure at a restart dropped
    an account's repos with nothing in the session. Never raises."""
    global _DROPPED_ACCOUNTS_ANNOUNCED
    if not accounts or _DROPPED_ACCOUNTS_ANNOUNCED:
        return False
    _DROPPED_ACCOUNTS_ANNOUNCED = True
    try:
        print(f"belt-accounts-dropped: {', '.join(accounts)} NOT polled by this belt (identity "
              "check failed); their repos get no events until the belt restarts with the "
              "login fixed (harmonic-forge#1746)", flush=True)
    except (OSError, ValueError):
        return False
    return True


def belt_lane(queue_for: str | None) -> str:
    """The lane this belt serves, for the heartbeat and the afk cutoff (harmonic-forge#1398).

    The session's own `LANE` (the Monitor inherits it), else `--queue-for`. Not
    `lane_label`: a Lane 3 belt has no `--queue-for` and watches `l1`, so its
    label names the wrong lane."""
    env = (os.environ.get("LANE") or "").strip()
    if re.fullmatch(r"[lL]?[123]", env):
        return _belt_heartbeat.normalize_lane(env) if _belt_heartbeat else f"l{env[-1]}"
    return queue_for or "none"


def heartbeat_scope(repos: list[str] | None, scope_repo: str | None = None) -> str:
    """The belt's scope, parsed by `belt_heartbeat.scope_repos` (escaping happens once, in
    `belt_heartbeat.key`, the one key builder the heartbeat and the afk cutoff marker share): `--scope-repo` (the canonical belt's
    narrowing, harmonic-forge#1199) and `--repo` both count, else `all`."""
    if _belt_heartbeat is None:
        return "all"
    return "+".join(_belt_heartbeat.scope_repos(([scope_repo] if scope_repo else []) + list(repos or []))) or "all"


def write_poll_heartbeat(lane: str, workspace: str | None, repos: list[str] | None,
                         deadline_seconds: float | None, scope_repo: str | None = None) -> bool:
    """Record one finished poll (harmonic-forge#1398). The one writer of the belt
    heartbeat; it never raises, so a heartbeat that cannot be written costs the
    belt nothing but reads as stale to the next tick."""
    if _belt_heartbeat is None:
        return False
    try:
        _belt_heartbeat.write(lane, workspace or "none", heartbeat_scope(repos, scope_repo),
                              deadline=deadline_seconds)
        return True
    except OSError as exc:
        print(f"[watch_lane_posts] heartbeat write failed: {exc}", file=sys.stderr)
        return False


#: (lane, workspace, scope, episode) cutoffs this process has printed.
_AFK_CUTOFFS_PRINTED: set[tuple[str, str, str, str]] = set()


def announce_afk_idle_cutoff(lane: str, scope: str = "all", workspace: str | None = None) -> bool:
    """Print the afk idle-cutoff line, once per afk episode per belt (harmonic-forge#1398).

    Wall time, judged here by the watcher, not on a loop tick by the model: afk is
    on, this lane has recorded no action (`afk_toggle.record_lane_action`, called
    by the posting tools, never by the heartbeat) for `IDLE_CUTOFF_SECONDS`, and
    the cutoff was not already announced for this episode. The belt is the same
    (lane, workspace, scope) the heartbeat names.

    epoch-2 (cross-family): the line is printed and flushed BEFORE the marker is
    written. Marker first lost the line for good when the watcher died between
    the two (the marker said announced; nothing reached the session). Now a
    crash between them can only announce the episode again from the next
    process, the safe direction for a stop instruction. Within one process the
    episode is remembered, so a marker that cannot be written never repeats the
    line every poll. Never raises."""
    if _afk_toggle is None or _belt_heartbeat is None:
        return False
    try:
        workspace = workspace or "none"
        since = _belt_heartbeat.idle_cutoff_due(lane, workspace=workspace, scope=scope)
        if since is None:
            return False
        key = (lane, workspace, scope, since)
        if key in _AFK_CUTOFFS_PRINTED:
            return False
        print(f"afk-idle-cutoff {lane}: no lane action for "
              f"{_afk_toggle.IDLE_CUTOFF_SECONDS // 60} minutes while afk is on "
              f"(since {since}); stop this Monitor and the loop (skills/afk/SKILL.md)",
              flush=True)
        _AFK_CUTOFFS_PRINTED.add(key)
        if not _belt_heartbeat.mark_cutoff_announced(lane, since, workspace=workspace, scope=scope):
            print("[watch_lane_posts] afk cutoff marker not written; a restarted belt may "
                  "announce this episode again", file=sys.stderr)
        return True
    except Exception as exc:  # noqa: BLE001 - the belt must outlive a bad state file
        print(f"[watch_lane_posts] afk cutoff check failed: {exc}", file=sys.stderr)
        return False


def main() -> int:
    """The belt's entry point. harmonic-forge#958: the per-tick read cache is
    switched off however `_main` exits, so no caller inherits a tick's reads."""
    try:
        return _main()
    finally:
        _end_tick_reads()


def _main() -> int:
    global _ACCOUNT
    parser = _build_parser()
    args = parser.parse_args()

    #: harmonic-forge#1746 (S2): the plugin belt's code-pickup baseline, read
    #: (or re-sampled) before anything else can refuse or fast-forward.
    code_head = code_baseline() if staleness_ff.plugin_mode() else None

    _ACCOUNT = (args.account or _account_for_repo_arg(args.repo, args.account_repos)
                or _ACCOUNT)
    try:
        assert_identity(_ACCOUNT)
    except IdentityMismatch as exc:
        parser.error(str(exc))
    # The accounts this belt actually polls. `args.account_repos` itself is left EXACTLY as typed:
    # the canonical-command check (harmonic-forge#651) compares the parsed arguments, so rewriting
    # them to drop a dead account would make the belt refuse to start (harmonic-forge#820).
    effective_account_repos = args.account_repos
    if args.account_repos:
        verified, skipped = _verified_accounts(args.account_repos, _ACCOUNT)
        for account, why in skipped:
            print(f"[watch_lane_posts] WARNING: account {account} is NOT polled by this belt "
                  f"({why}); its repos are left out rather than polled as the wrong login",
                  file=sys.stderr)
        announce_dropped_accounts([account for account, _why in skipped])
        effective_account_repos = ",".join(verified)

    if args.issues and not args.repo:
        parser.error("--issues requires --repo")
    if args.queue_for and not (args.repo or args.account_repos):
        parser.error("--queue-for requires --repo or --account-repos")
    _belt_lock_entry = _enforce_canonical_belt(parser, args)
    _check_git_staleness(parser)
    serving_lane = belt_lane(args.queue_for)
    belt_scope = heartbeat_scope(args.repo, args.scope_repo)
    _belt_lock_handle = _acquire_belt_lock(  # noqa: F841
        _belt_lock_entry["lock"], _belt_lock_entry.get("workspace_lock"))
    # Union, not replacement: an explicitly named --worktrees path stays
    # watched. It no longer doubles as a repo-root seed (harmonic-forge#594) --
    # roots are named to --all-worktrees, so --worktrees has one job again.
    explicit_worktrees = list(args.worktrees)
    repo_roots = args.all_worktrees          # None = flag absent; [] = bare flag

    def current_worktrees() -> list[str]:
        if repo_roots is None:
            return explicit_worktrees
        # Re-read every cycle (harmonic-forge#590): `repo_roots` is stable, but
        # the worktrees inside each root are not.
        print("[watch_lane_posts] --all-worktrees enumerating:", file=sys.stderr)
        return sorted(set(explicit_worktrees) | set(enumerate_repo_roots(repo_roots)))

    if repo_roots is not None and effective_account_repos:
        # --account-repos supplies the roots so --all-worktrees needs no paths:
        # the repo set is derived once, and each repo's local checkout is found
        # by convention under --checkout-dir (harmonic-forge#596).
        try:
            repo_roots = list(repo_roots) + manifest_worktree_roots(
                effective_account_repos, args.workspace)
        except AccountReposUnavailable as exc:
            parser.error(str(exc))
    if repo_roots is not None and args.scope_repo:
        # harmonic-forge#1199 AC3: only the scoped repo's roots.
        scoped_roots = _scope_roots(args.scope_repo, effective_account_repos, args.workspace)
        repo_roots = [r for r in repo_roots if r in scoped_roots]
        if not repo_roots:
            parser.error(f"--scope-repo {args.scope_repo}: no checkout root in this workspace")
    if repo_roots is not None:
        try:
            args.worktrees = current_worktrees()
        except RootNotARepo as exc:
            parser.error(str(exc))
        print(f"[watch_lane_posts] --all-worktrees enumerated "
              f"{len(args.worktrees)} live worktree(s)", file=sys.stderr)
    if not args.worktrees and not args.issues and not args.queue_for:
        parser.error("give at least one of --worktrees, --repo/--issues, "
                     "--all-worktrees, or --queue-for")
    if not args.watch and not args.queue_for:
        parser.error("--watch is required unless --queue-for is given")

    watch = set(args.watch)
    repos: list[str] = list(args.repo or [])
    if effective_account_repos:
        try:
            derived = manifest_repos(effective_account_repos, args.workspace)
        except AccountReposUnavailable as exc:
            parser.error(str(exc))
        print(f"[watch_lane_posts] --account-repos {effective_account_repos}: "
              f"{len(derived)} non-archived repo(s)", file=sys.stderr)
        repos = sorted(set(repos) | set(derived))
    if args.scope_repo:
        repos = [r for r in repos if r == args.scope_repo]
        if not repos:
            parser.error(f"--scope-repo {args.scope_repo} is not among this belt's repos")
    if len(repos) > 1 and args.issues:
        parser.error("--issues takes a single --repo: an issue number means nothing "
                     "without exactly one repo to resolve it against")
    static_pairs = {(repos[0], n) for n in args.issues} if repos else set()
    #: harmonic-forge#691 preclose finding 2. A belt-invocation-level
    #: property, fixed at arm time -- NOT "did this tick happen to find zero
    #: worktrees", which fluctuates every cycle and would wrongly toggle the
    #: carry-forward behavior below. `repo_roots is not None` covers
    #: `--all-worktrees` even on a cycle where it currently enumerates
    #: nothing; `explicit_worktrees`/`args.issues` cover `--worktrees`/
    #: `--repo --issues`. When none of the three were ever given (Lane 3's
    #: canonical belt: `--queue-for l3` alone), `read_queue_candidates` --
    #: a full re-read of the candidates directory every tick, never a
    #: partial scan -- is the ONLY candidate source, so an issue's absence
    #: from it this tick is a decisive "no longer queue-eligible" signal,
    #: not the worktree-scan ambiguity `queue_cycle`'s carry-forward logic
    #: was written to protect against.
    recorded_only = not explicit_worktrees and not args.issues and repo_roots is None
    since = _now()
    print(f"[watch_lane_posts] worktrees={args.worktrees or None} "
          f"static={sorted(static_pairs) or None} queue_for={args.queue_for or None} "
          f"lanes={sorted(watch) or None} every {args.interval}s", file=sys.stderr)
    _report_resolutions(drop_closed_targets(
        [(path, *resolve_worktree(path)) for path in args.worktrees]))

    # Keyed by BELT IDENTITY, not just by target (harmonic-forge#599 preclose
    # finding). Lane 1 (`--watch l2 --watch l3`) and Lane 2 (`--watch l1`) are
    # prescribed to run simultaneously and both enumerate the same worktrees, so
    # a shared file meant Lane 2's successful cycle advanced past the window
    # Lane 1 was down for -- and Lane 1 never read it, in that session or any
    # later one. `Watermarks`' own docstring makes this argument one level up
    # about accounts vs repos; the process axis was the one left unkeyed.
    belt_id = "-".join(sorted(watch)) or "none"
    if args.queue_for:
        belt_id += f"+q{args.queue_for}"
    if args.workspace:
        # harmonic-forge#917: two workspaces' belts for one lane are different
        # processes over different repos; their watermarks, seen-sets and tick
        # logs must not interleave (harmonic-forge#685).
        # The first arm under the new key primes once and says so (PRIMED at
        # first arm, harmonic-forge#697); that announcement is the upgrade
        # boundary, deliberately not a state copy (harmonic-forge#917 sticky-wicket).
        belt_id += f"@{args.workspace}"
    if args.scope_repo:
        # harmonic-forge#1199 AC4: its own state; nothing copied from `@ws`.
        owner, _, name = args.scope_repo.partition("/")
        belt_id += f"~{owner}__{name}"
    watermarks = Watermarks(_BELT_STATE / "watermarks" / belt_id)
    seen = SeenSet(_BELT_STATE / f"seen-{belt_id}.tsv")
    #: harmonic-forge#1831 reforge: the hold episodes this belt already announced.
    _load_held_announced(_BELT_STATE / f"held-{belt_id}.json")
    #: harmonic-forge#1007: which queued markers this belt offered, to which
    #: lane session -- so a re-arm does not re-offer an unchanged item.
    offers = OfferState(_BELT_STATE / f"offered-{belt_id}.json",
                        max_age_days=belt_candidates.DEFAULT_MAX_AGE_DAYS)
    offer_session = session_identity()
    #: harmonic-forge#685. Keyed by `belt_id` for the same reason the seen-set
    #: is: two belts with different watch/queue arguments are different
    #: processes and their ticks must not interleave into one file.
    #: `DESIGN.md:529` requires this path be reported at arm time.
    tick_log_path = _BELT_STATE / f"ticks-{belt_id}.jsonl"
    lane_label = args.queue_for or (sorted(watch)[0] if watch else "none")
    print(f"[watch_lane_posts] tick log: {tick_log_path}", file=sys.stderr)
    #: Targets this belt has already primed. PER TARGET, not one scalar for the
    #: run: a target whose first fetch failed never got a priming pass, then
    #: replayed its whole overlap window as new -- priming inverted into the
    #: thing it exists to prevent.
    primed_targets: set[str] = set()
    # A target already in the seen-set was primed by an earlier session, so it
    # must not be primed again -- re-priming would suppress live work.
    # harmonic-forge#697: this comment was true and nothing enforced it, so
    # every 30-minute re-arm re-primed and swallowed the gap between monitors.
    # `allow_priming` is what enforces it now.
    allow_priming = priming_allowed(seen)
    #: harmonic-forge#1516: the recorded discussion candidates present at a
    #: genuine first arm (primed like any arm-time target); None until the first
    #: cycle reads them.
    arm_discussion_pairs: "set[tuple[str, int]] | None" = None
    if seen._state:
        print(f"[watch_lane_posts] resuming: {len(seen._state)} comment(s) "
              f"already recorded in {seen.path.name}", file=sys.stderr)
    else:
        print("[watch_lane_posts] first arm for this belt: each target's "
              "opening cycle PRIMES (records without announcing) so arming does "
              "not replay history. Suppressed markers are listed per target.",
              file=sys.stderr)

    last_discovered: set[tuple[str, int]] = set()
    last_queue: dict[tuple[str, int], str] = {}
    #: harmonic-forge#583 AC4. Keyed by worktree path (not `(repo, issue)`
    #: -- a worktree checks out a new branch/issue over its lifetime, and
    #: the report must clear the moment it does, not linger keyed to an
    #: issue nobody is on anymore). `None` is a real, checked "nothing to
    #: report" value, not "not yet checked" -- see `report != last_ahead.get`
    #: below, which only reprints on an actual state CHANGE.
    last_ahead: dict[str, str | None] = {}
    #: A queue-for mode reports its queued count once at the first
    #: evaluation, even if it is zero -- silence and "confirmed watching
    #: nothing" must not look the same (harmonic-forge#570 preclose finding:
    #: AC6's guarantee was implemented for --worktrees only, and both
    #: prescribed Lane 1 and Lane 3 commands pass no --worktrees).
    first_queue_report = True
    #: harmonic-forge#638 AC1/AC5: consecutive cycles with zero stdout lines.
    #: Reset to 0 the moment any cycle finds something; the sleep at the
    #: bottom of the loop backs off with it via `next_poll_interval()`.
    quiet_streak = 0
    #: harmonic-forge#680 AC3: counted, not derived. The window's own poll
    #: count is printed when it ends.
    polls_this_window = 0
    #: Monotonic so a wall-clock adjustment mid-window cannot move the
    #: deadline. `None` keeps the pre-#680 unbounded loop.
    deadline = (_monotonic() + args.deadline_seconds
                if args.deadline_seconds else None)
    #: The interval actually used last cycle, so a CHANGE (not every cycle)
    #: gets a stderr line -- AC5's measured-saving record, not silent tuning.
    last_reported_interval = args.interval
    # Poll FIRST, sleep after (harmonic-forge#596). Sleeping first meant a belt
    # printed nothing until one whole interval had elapsed -- ten minutes of
    # silence for the suspenders' 600s sweep, which is documented as a one-shot
    # backstop you run and read. "A monitor that never printed a status line is
    # not proof it is watching anything" is this protocol's own rule; making the
    # operator wait an interval to find out is the same failure, deferred.
    #: harmonic-forge#1890: the watched lanes' digits, whose same-machine posts
    #: wake the inter-poll sleep early.
    nudge_digits = sorted(lane[1:] for lane in watch)
    while True:
        # harmonic-forge#1890: this poll's start and each watched lane's
        # last_action signature then; a change after it wakes the sleep early.
        poll_started = _monotonic()
        nudge_baseline = _nudge_signatures(nudge_digits)
        now = _now()
        #: harmonic-forge#685. One record per tick, written unconditionally
        #: near the bottom of this loop body (there is no `finally` -- an
        #: uncaught exception this cycle skips the write, same as it skips
        #: everything else below it; this loop has no exception handling to
        #: hook one onto) so a quiet tick is still recorded even when nothing
        #: is printed. `DESIGN.md:360`: "a quiet tick that writes nothing is
        #: indistinguishable from a dead monitor" -- so the write does not
        #: depend on `cycle_emitted`, while chat output still does.
        #: The class has existed and been tested since harmonic-forge#519 with
        #: no caller; this is the caller.
        tick = TickLog(path=tick_log_path, lane=lane_label, trigger="belt")
        #: `_COUNTER` is module-level and accumulates for the life of the
        #: process, so handing it to the tick directly would report a running
        #: total as this tick's cost — rising every cycle and never matching
        #: what the tick actually spent. Snapshot here, subtract at write.
        #: A zero left in the record would be worse than absent: `belt_report`
        #: reads it as a real measurement.
        _calls_at_start = (_COUNTER.calls_rest, _COUNTER.calls_graphql,
                           _COUNTER.http_requests, _COUNTER.calls_304,
                           _COUNTER.calls_conditional, _COUNTER.calls_403_secondary)
        try:
            _etag_cache.prune()  # harmonic-forge#1393: entries unused for 24 hours go
        except Exception as exc:  # noqa: BLE001 - a cache sweep must never stop the belt
            print(f"[watch_lane_posts] etag cache prune failed: {exc}", file=sys.stderr)
        _COUNTER.ratelimit.clear()  # harmonic-forge#959: a per-tick snapshot
        _reset_tick_reads()  # harmonic-forge#958 AC5: the memo never spans two ticks
        #: harmonic-forge#638 AC1: whether THIS cycle emitted any stdout
        #: line at all, across every source below (queue-for,
        #: comment-watch, branch-ahead). Drives `quiet_streak`.
        cycle_emitted = False

        # Re-enumerated every cycle, not frozen at arm time: a Monitor lives
        # for the whole session, and Lane 2 creates worktrees during it
        # (harmonic-forge#590 preclose finding). Every other discovery step in
        # this loop is already re-derived; this one now is too.
        try:
            args.worktrees = current_worktrees()
        except RootNotARepo as exc:
            # A root that vanished mid-session (deleted, unmounted) is a reason
            # to shout and keep watching the set we had -- not to die. A dead
            # belt is the one failure this protocol cannot tolerate, and
            # `parser.error` at arm time already caught the typo case.
            print(f"[watch_lane_posts] {exc} -- keeping the previous worktree set",
                  file=sys.stderr)
        resolutions = drop_closed_targets(
            [(path, *resolve_worktree(path)) for path in args.worktrees])
        discovered = {pair for _, pair, _ in resolutions if pair is not None}
        if discovered != last_discovered:
            print(f"[watch_lane_posts] now watching {sorted(discovered | static_pairs)}",
                  file=sys.stderr)
            _report_resolutions(resolutions)
            last_discovered = discovered

        mode = args.queue_for
        queue: dict = last_queue
        ok_repos: set[str] = set()
        if mode:
            label = "queue-for"
            print(f"[watch_lane_posts] {label}-{mode} scanning "
                  f"{len(repos)} repo(s):", file=sys.stderr)
            #: harmonic-forge#686/#691 (rescoped). The candidate set is what
            #: this belt already holds — issues its worktrees currently
            #: name, any `--repo/--issues` handed to it, and any
            #: `(repo, issue)` any of the three marker-posting tools has
            #: recently recorded AND whose newest entry is queue-eligible
            #: for THIS `mode` (harmonic-forge#691 AC2' — the no-worktree-yet
            #: replacement for #686's removed scan, kind/poster-filtered so
            #: the set stays at single digits per tick) — never a scan.
            #: `discovered` is re-derived from live branches every cycle
            #: just above, so a worktree that switches branches changes the
            #: set without any GitHub call; `read_queue_candidates` is
            #: likewise a local file read, never a GitHub call.
            store_read_at = dt.datetime.now(dt.timezone.utc)
            posted_candidates = read_queue_candidates(repos, mode)
            recent_retracted: set[tuple[str, int]] = set()
            queue, lines, ok_repos = queue_cycle(
                repos, mode, last_queue, now,
                candidate_pairs=discovered | static_pairs | posted_candidates,
                recorded_only=recorded_only, store_read_at=store_read_at,
                offers=offers, session=offer_session, tick=tick,
                recent_retracted=recent_retracted)
            # harmonic-forge#1713 AC2: Lanes 2 and 3 hear a retraction only for
            # an issue their task list holds, or one offered within the re-offer
            # window (preclose 3); the rest goes to stderr.
            lines = route_owed_lines(lines, serving_lane, tick, held=recent_retracted)
            if first_queue_report:
                # Reports repos that ACTUALLY REPORTED, not len(argv). A run
                # where every search failed used to print a line byte-identical
                # to two genuinely quiet repos (harmonic-forge#596 preclose).
                print(f"[watch_lane_posts] {label}-{mode}: {len(queue)} "
                      f"issue(s) queued now across {len(ok_repos)}/{len(repos)} "
                      f"repo(s) that reported", file=sys.stderr)
                first_queue_report = False
            deliver_queue_lines(lines, offers)
            if lines:
                cycle_emitted = True
            _record_line_refs(tick, lines)
            last_queue = queue

        # harmonic-forge#599. `SKILL.md` declares dedup as one mechanic with
        # three parts and says "Do not simplify it back"; this path had none of
        # them -- one in-memory `since`, advanced unconditionally after a fetch
        # that swallowed failures to `[]`. A rate limit therefore lost that
        # window permanently and silently, which is the failure the mechanic
        # exists to prevent, in the file that documents it as mandatory.
        #
        deferred_advances: list[tuple[str, str, dt.datetime]] = []
        #: harmonic-forge#1516: recorded no-worktree discussions (a Plan-First
        #: ratification) join the comment watch. A local store read, no scan.
        discussion_candidates = read_watched_discussion_candidates(repos, watch)
        live_candidates, arm_discussion_pairs = split_live_discussion_candidates(
            discussion_candidates, arm_discussion_pairs, allow_priming)
        comment_lines, comment_fetch_failed = comment_watch_cycle(
            sorted(discovered | static_pairs | set(discussion_candidates)), watch,
            now, watermarks, seen, primed_targets, tick,
            allow_priming=allow_priming, deferred_advances=deferred_advances,
            self_lane=args.queue_for, live_candidates=live_candidates)
        # harmonic-forge#697: flush, then promote, then advance -- in that
        # order, inside one tested function.
        deliver_comment_lines(comment_lines, seen, watermarks, deferred_advances)
        if comment_lines:
            cycle_emitted = True
        since = now

        #: harmonic-forge#583 AC4 preclose finding: this was gated on `"l2"
        #: in watch`, which reads as "surface *other* lanes' Lane 2 posts to
        #: me" -- the lane that actually owns a worktree and could be the
        #: one silently ahead of `origin/main` (Lane 2, per its own
        #: `belt-and-suspenders` command, `--worktrees ... --watch l1`) by
        #: definition never passes `--watch l2` for itself. `branch_ahead_
        #: lines` runs for every resolved worktree unconditionally.
        #: harmonic-forge#590 amends the second half of this note: it used to
        #: say Lane 1's belt has no `--worktrees` and so this is a no-op
        #: there. Lane 1's belt is now worktrees-first, so it is NOT a no-op,
        #: and the abandoned checkouts of closed issues would report as
        #: permanently "ahead" (main squash-merged their work). That is why
        #: `resolutions` is filtered through `drop_closed_targets` above --
        #: the filter, not an empty list, is what keeps this honest now.
        # harmonic-forge#1713 AC2: a branch-ahead line streams to Lanes 2 and 3
        # only when an open entry for the issue waits on another lane. Routed by
        # kind inside `branch_ahead_lines`, so a logged notice is not recorded as
        # announced (preclose 1, 8). The per-belt store is seeded once from the
        # per-lane one (`legacy_path`).
        ahead_lines = branch_ahead_lines(
            resolutions, last_ahead,
            _branch_notices_path(_notice_lane(args.queue_for), args.workspace, belt_scope),
            route=lambda found: route_owed_lines(found, serving_lane, tick, kind=BRANCH_AHEAD),
            legacy_path=_legacy_notices_path(_notice_lane(args.queue_for)), scope=belt_scope)
        for line in ahead_lines:
            print(line)
            sys.stdout.flush()
            cycle_emitted = True
        _record_line_refs(tick, ahead_lines)

        # harmonic-forge#638 AC1/AC2/AC3: back off on sustained quiet, reset
        # the moment anything is found -- or the moment anything is merely
        # KNOWN to still be outstanding (`cycle_is_quiet`, preclose findings
        # 1/2: a still-queued unchanged item and a failed fetch both print
        # nothing, and neither may read as "nothing found"). `next_poll_
        # interval` cannot return anything but a positive number of seconds
        # (AC2) -- there is no branch here that skips the sleep-and-continue.
        #: harmonic-forge#685. Written before the sleep, unconditionally —
        #: including on a quiet tick, which is the case the record exists for.
        #: `repo_result` distinguishes "polled and matched nothing" from "never
        #: polled", so a blind poll cannot read as a quiet one in the log the
        #: same way `N/M repo(s) that reported` already keeps it honest on
        #: stderr.
        quiet = cycle_is_quiet(cycle_emitted, queue, mode, ok_repos, repos,
                                comment_fetch_failed)

        #: harmonic-forge#685. Written AFTER `cycle_is_quiet`, deliberately.
        #: An earlier draft wrote before it and labelled the tick from
        #: `cycle_emitted` alone — so a tick whose comment fetches had all
        #: failed (`comment_fetch_failed`) printed nothing and was recorded
        #: byte-identically to a genuinely quiet one. `cycle_is_quiet`'s own
        #: docstring is that "I do not know" must never read as "nothing
        #: found", and computing it nine lines after the record was already on
        #: disk defeated exactly that.
        if mode:
            #: harmonic-forge#686 preclose finding 3. `ok_repos` is only ever
            #: populated inside `if mode:` above -- a comment-watch-only run
            #: (no `--queue-for`, e.g. `--repo X --issues N
            #: --watch l1`) never touches it, so recording this loop
            #: unconditionally wrote `ok=False` for every repo on every tick
            #: of a belt that made zero failing calls: `repos` is populated
            #: from `--repo`/`--account-repos` independent of `mode`, but
            #: "reported" is a queue-cycle-only concept. `belt_report` then
            #: counted those as `errored` and printed a failure count against
            #: a repo that never failed anything -- manufactured telemetry,
            #: the false-confidence failure in the other direction.
            for _r in repos:
                #: BARE repo: `belt_report` labels rows `<account>/<repo>`,
                #: so passing the owner-qualified form yields
                #: `vitalharmony/vitalharmony/hrse` and matches no ref's
                #: repo half.
                tick.repo_result(_account_of(_r), _r.rsplit("/", 1)[-1], _r in ok_repos)
        tick.counter = CallCounter(
            calls_rest=_COUNTER.calls_rest - _calls_at_start[0],
            calls_graphql=_COUNTER.calls_graphql - _calls_at_start[1],
            http_requests=_COUNTER.http_requests - _calls_at_start[2],
            calls_304=_COUNTER.calls_304 - _calls_at_start[3],
            calls_conditional=_COUNTER.calls_conditional - _calls_at_start[4],
            calls_403_secondary=_COUNTER.calls_403_secondary - _calls_at_start[5],
            ratelimit=dict(_COUNTER.ratelimit),
        )
        if comment_fetch_failed:
            tick.actions_taken.append("comment-fetch-failed")
        #: harmonic-forge#686 preclose finding (related to 4): this used to
        #: read `cycle_emitted` directly, the same "I do not know" vs
        #: "nothing found" conflation `cycle_is_quiet` exists to fix -- a
        #: tick with a non-empty unchanged queue, or an under-reporting
        #: repo, prints nothing (`cycle_emitted=False`) but is not quiet.
        #: `quiet`, computed just above, is the one value that already
        #: accounts for all of that; label from it, not from the raw print
        #: flag it was derived to replace.
        tick.actions_taken.append("quiet" if quiet else "emitted")
        try:
            tick.write()
        except OSError as exc:
            #: A telemetry write must never kill the belt — a dead belt is the
            #: one failure this protocol cannot tolerate (DESIGN.md).
            print(f"[watch_lane_posts] tick log write failed: {exc}",
                  file=sys.stderr)
        write_poll_heartbeat(serving_lane, args.workspace, args.repo, args.deadline_seconds,
                             args.scope_repo)
        announce_afk_idle_cutoff(serving_lane, heartbeat_scope(args.repo, args.scope_repo),
                                 args.workspace)
        _end_tick_reads()  # harmonic-forge#958: nothing cached outlives its tick
        quiet_streak = 0 if not quiet else quiet_streak + 1
        polls_this_window += 1
        if staleness_ff.plugin_mode():
            pick_up_deployed_code(parser, code_head, polls_this_window)
        sleep_for = sleep_before_next_poll(
            args.interval, quiet_streak, deadline, _monotonic())
        if sleep_for is None:
            # harmonic-forge#680 AC3: the MEASURED count, printed at the one
            # moment it is known. A number derived from the schedule is the
            # same species of claim as the 3000s cap that was never reachable.
            print(f"[watch_lane_posts] window complete: {polls_this_window} poll(s) "
                  f"in {args.deadline_seconds}s (base interval {args.interval}s). "
                  "Re-arm to continue.", file=sys.stderr)
            return 0
        if sleep_for != last_reported_interval:
            print(f"[watch_lane_posts] next poll in {sleep_for}s "
                  f"(base {args.interval}s, quiet_streak={quiet_streak})",
                  file=sys.stderr)
            last_reported_interval = sleep_for
        if _sleep_or_nudge(sleep_for, nudge_digits, nudge_baseline,
                           floor_until=poll_started + _NUDGE_FLOOR_S, clock=_monotonic):
            print("[watch_lane_posts] early poll: lane action seen at "
                  f"{dt.datetime.now(dt.timezone.utc).strftime('%Y-%m-%dT%H:%M:%SZ')}",
                  file=sys.stderr)


if __name__ == "__main__":
    raise SystemExit(main())
