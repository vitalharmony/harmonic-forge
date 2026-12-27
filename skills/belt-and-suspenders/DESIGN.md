# Belt and suspenders — design and rationale

This is the former body of `SKILL.md`, moved here by harmonic-forge#659. The
skill no longer tells lanes to read it: arming is `python3
~/harmonic-forge/tools/lane/belt_plan.py` plus exactly the calls it prints, and
`tools/hooks/enforce_belt_arming.py` denies any other arming call. This file is
the reasoning behind the mechanics, for people changing them. The only edits
made in the move retire Lane 3's repo-wide sweep -- the retired
account-wide belt sweep (harmonic-forge#659), which exhausted the shared
REST budget twice on 2026-09-14.

Two independent ways to discover work, so a handoff cannot be missed because one
of them failed. `LANE` selects the role; everything else here is shared.

The mechanics live in `~/harmonic-forge/tools/gh/belt_mechanics.py`, not in
this file. That is deliberate: a mechanic described in prose gets re-derived
by each role at read time — three implementations wearing one description,
which is the defect this skill exists to eliminate. This file itself lives at
`harmonic-forge/skills/belt-and-suspenders/SKILL.md`, two directories below
the repo root, so a bare relative `tools/gh` path reads as skill-relative here
and resolves to nothing — every path below is written absolute, rooted at
`~/harmonic-forge/`, for exactly that reason (harmonic-forge#570).

## Invariants (enforced by watch_lane_posts.py)

harmonic-forge#651: these four held as prose alone through a 2026-09-14
incident that exhausted the account's shared REST budget. They are now
mechanically enforced (`CANONICAL_BELTS`, a per-lane-per-workspace `flock`, and a local
git staleness refusal) — this list states them, it does not implement them.

- **Arm the canonical command once.** There is exactly one argument set per
  `LANE` value, and the script refuses anything else, printing the command to
  copy. Lane 3's second entry, its sweep, is retired (harmonic-forge#659).
- **A duplicate exits 4 by design.** A second arm for a lane already armed
  is not a bug to investigate; it is the mechanism working.
- **Never convert a sweep into a Monitor.** The retired account-wide belt
  sweep was the suspenders' one-shot backstop. Arming it as a persistent
  `Monitor` is harmonic-forge#590's regression, not a stronger belt.
- **Never ask the operator whether to stop.** The belt never pauses, ever —
  and since harmonic-forge#680 that is true in practice and not only as a
  claim: it polls at its armed interval for the whole window (see "The belt
  never pauses" below). It previously backed off past its own container's
  lifetime and went blind for the last ~20 minutes of every quiet window.
- **A post landing at any moment is delivered exactly once across arms**
  (harmonic-forge#697). Only a belt's genuine first arm primes: an empty
  seen-set **and** no watermark for the target, since a quiet first arm
  leaves the seen-set empty too. A re-arm emits everything unseen in its overlap window, so a post
  landing between two monitors is announced by the second. An emit is
  recorded `pending`. Only after its line is flushed is it promoted to
  `emitted` and that target's watermark advanced, so a monitor killed in
  between re-fetches and re-emits on the next arm, however late that is. First-arm
  suppression is named on stdout as well as stderr. Before this, every
  30-minute re-arm re-primed and silently swallowed the gap: two hrse Lane 3
  specs were lost in about 30 seconds.

## The belt is `watch_lane_posts.py` — copy the command, don't rebuild it

**One command per lane per workspace (harmonic-forge#917).** Each command
below carries `--workspace kenekted|leasepal|vh`, which restricts
`--all-worktrees` and `--account-repos` to that workspace's `projects.toml`
projects, so the three lane workspaces never queue the same issue. Each
workspace's belt has its own lock (`belt-lane<N>-<ws>.lock`) and its own
`belt_id` state (`…@<ws>`). `belt_plan.py` prints the one for the session's
checkout; the arming hook and the watcher itself deny any other. A new
workspace in `projects.toml` needs its three commands added here and in the
watcher's module docstring; `test_belt_skill_matches_table.py` enforces it.

**The lane plugin's monitor runs the belt with no deadline (harmonic-forge#1746).**
The launcher loads `tools/routing/mod` into every Claude lane session
(`LANE_ROUTE_MOD=1`), and its `experimental.monitors` entry starts a POSIX `sh`
supervisor loop the first time this skill runs. Before each start the loop
exports `BELT_PLUGIN_MONITOR=1` and `BELT_CODE_HEAD` (the plugin checkout's
HEAD), then runs `belt_plan.py --exec-plugin-monitor`, which writes the
supervisor's claim and execs the watcher with a `PLUGIN_BELTS` argv: the
canonical one without `--deadline-seconds`, with the same locks, so a plugin
belt and its harness fallback never run together. The watcher accepts that argv
only with `BELT_PLUGIN_MONITOR=1`, and the arming hook denies any Bash or Monitor
command naming the flag or the variable. That deny is a raw substring match, so
it over-denies: a read-only mention (`git grep`, `git log -S`, a commit message,
a heredoc body, `gh … --body`) is denied too. This is a stated residual (operator
D20a): the deny fails closed, and a session that must mention either token uses
Read, Grep or Edit instead of Bash.

Lane 1's plugin belt is scoped to the checkout's own repo (operator D15a); Lanes
2/3 run the unscoped one. Stated limit (operator D20a): the plugin belt serves
only that scope. A Lane 1 session that owns other repos in its workspace arms
each of them with `belt_plan.py --repo <r>` as a harness belt, which keeps the
30-minute expiry and its re-arm wake; only the checkout's own repo is free of
expiry wakes.

The plugin belt is one process for the session, so it picks up deployed code
itself (operator D16a, reforged after the sticky-wicket verdict
issuecomment-7428197469): every sixth poll it runs the startup staleness check,
and on every poll it compares the checkout HEAD with `BELT_CODE_HEAD`. A
fast-forward (decided inside `staleness_ff._reexec`), a moved HEAD, or a table
refusal at a moved HEAD exits 75, and the loop restarts it through `belt_plan.py`
with no argv replayed (systemd's `RestartForceExitStatus=` contract). Any other
exit ends the loop with that status, loudly (the harness's `script failed`
notice, on which the skill arms `belt_plan.py --fallback`); the loop never
retries a non-75 exit (operator D20a). More than 5 restarts in 10 minutes (a
heavy deploy run is about 4) prints one `belt-plugin-monitor: not started` line
naming the plugin log and exits 3.

The watcher keeps its own failures visible to the session: a missing
`BELT_CODE_HEAD` baseline is re-sampled on every later poll until one read
succeeds, a secondary account dropped by a failed identity check is named in one
`belt-accounts-dropped:` stdout line per process (its stderr warning reaches only
the plugin log), and the afk cutoff line is printed and flushed before its
announcement marker is written (a crash between them can repeat the line from a
new process, never lose it).

Accepted residuals (epoch-2): the claim and the belt lock are separate files, so
races between them are not closed in code. A live claim can suppress the
fallback before the plugin watcher holds the lock; if a harness watcher wins the
lock in that gap, or in the gap of an exit-75 restart, the plugin watcher exits
4, which the loop passes through. That exit is announced (the harness's
`script failed` notice, on which the skill arms `belt_plan.py --fallback`), and
the harness belt that won keeps the workspace served. A second session's
supervisor can overwrite the first's claim for the same scope before learning
the first holds the lock; it then exits 4 the same way, the first session's
next `belt_plan.py` reads the claim as not its own, and it arms the fallback.

Served-ness is the supervisor's claim, not `TaskList` (which never lists a
plugin monitor): `belt_plan.py` prints `plugin_monitor` only while the claim for
the resolved scope names a live supervisor (pid and start time) in the caller's
session, waiting a few seconds for it on a first arm. A plugin monitor is never
restarted (not after a crash, a `TaskStop`, or a later run of this skill), so
whenever `plugin_monitor` is absent the skill makes the harness `Monitor` call,
and every re-arm takes `belt_plan.py --fallback`. Its stderr goes to
`~/.claude/state/belt/plugin-l<N>-<ws>-<scope>.log`.

**The upgrade to scoped belts is a one-time, visible cost, deliberately not
handled in code** (harmonic-forge#917 sticky-wicket). A scoped belt's state is
keyed `…@<ws>`, so its first arm primes once and prints `PRIMED at first arm,
not announced` for what it suppressed (harmonic-forge#697), each marker with
its comment URL; those markers are not re-announced, so read them from the
thread (harmonic-forge#921). A belt armed before #917 keeps the unscoped
`belt-lane<N>.lock` until its Monitor expires, so for that one lifetime a
workspace session may see a marker twice; stop the stale Monitor or wait it out.

**`watch_lane_posts.py` already is the belt.** It re-derives `(repo, issue)`
from a worktree's live branch every cycle, has a `--queue-for` mode for a lane
with no issue in hand, and reports what it resolved and did not (never
silently — see the last bullet below). A fresh session that reads
`belt_mechanics.py`, understands it, and then hand-writes a fourth poller has
not failed to understand the mechanics — it failed to be told that reading is
the whole job. That happened three times in one session, once per lane
(harmonic-forge#570): a session that wrote its own belt has re-derived
something this skill already names, and **that re-derivation is the defect**,
the same one `belt_mechanics.py`'s existence already eliminated one level
down.

**Which lines wake a lane (harmonic-forge#1713).** The belt stays a `Monitor`
with main's lifecycle; it filters only what it streams. For Lanes 2 and 3 a
`left-queue-for-<lane>` line streams only while the session's task list holds an
open entry for the issue (or it was offered within the re-offer window), and a
branch-ahead line only while an open entry for it names another lane as owner
(or is `in_progress`); the rest goes to stderr. An unreadable task list
streams, and no other line kind is ever filtered. Ending the 30-minute expiry
wake (the issue's original AC1) moved to a follow-up that adopts a plugin
monitor; the epoch-1 one-shot watcher was dropped (operator D5, sticky-wicket
scope cut).

**Arming is one mechanism per half, never four.** The belt is a `Monitor` on
the command below; the suspenders are `/loop` (further down). `CronCreate` and
a hand-written poller script are neither — arming either of them alongside a
`Monitor` is not extra safety, it is an unrequested second live protocol with
its own bugs to debug later.

**The literal command, per lane** — a lane between issues sits on a detached
HEAD with no issue number as its *normal* resting state (confirmed live,
cross-lane evidence on harmonic-forge#570), so a command that only works
mid-issue is not the command to arm:

- **Lane 1** — **worktrees first.** Lane 1 has no worktree *on an issue branch*,
  but it can see every worktree there is, and that set is what is actually in
  flight. Enumerate them rather than listing them: `~/Harmonic_Projects/.worktrees/<repo>-<issue>-impl`
  checkouts appear and vanish per issue, so a hardcoded list narrows the belt
  silently (harmonic-forge#590).

  ```
  python3 ~/harmonic-forge/tools/gh/watch_lane_posts.py --all-worktrees --account-repos vitalharmony,harmonicarchitect --queue-for l1 --watch l2 --watch l3 --interval 300 --deadline-seconds 1800 --workspace kenekted
  python3 ~/harmonic-forge/tools/gh/watch_lane_posts.py --all-worktrees --account-repos vitalharmony,harmonicarchitect --queue-for l1 --watch l2 --watch l3 --interval 300 --deadline-seconds 1800 --workspace leasepal
  python3 ~/harmonic-forge/tools/gh/watch_lane_posts.py --all-worktrees --account-repos vitalharmony,harmonicarchitect --queue-for l1 --watch l2 --watch l3 --interval 300 --deadline-seconds 1800 --workspace vh
  ```

  **`--queue-for l1` catches a Lane 2 plan with no worktree yet through a
  second, non-scanning source (harmonic-forge#691).** The account-wide
  `search/issues` scan that used to be the only thing that saw a plan
  sitting there is gone by explicit operator ruling (below) — a Plan-First
  issue has *no worktree*, because the branch is created only in response
  to Lane 1's approval, so a worktree/`--issues`-only candidate set would
  never see it, reopening the four-stalled-plans symptom (harmonic-forge#618).
  The replacement is not a scan: `l2_post.py` (the tool that posts the
  `plan` marker) records `{repo, issue, kind, posted_by}` through the
  shared `belt_candidates.py` module the moment it posts, and the belt
  reads that record as an additional candidate source, pre-filtered to
  what's actually eligible for `l1`'s queue (`kind` in `QUEUE_KINDS["l1"]`
  and `posted_by` in `QUEUE_POSTERS["l1"]`) — no GitHub call, and a
  candidate exists only because a session already handed it a number. See
  `read_queue_candidates` in `watch_lane_posts.py` and `belt_candidates.py`
  itself.

  **A lane's inbound work has no worktree, because the worktree is created in
  response to it.** That is the general property, seen three times now — Lane
  2's handoff (#596), Lane 1's plan (#618). Lane 3 never showed the symptom
  only because its inbound was queue-discovered from the start — which was
  **not** a structural exemption, as this line used to imply. Queue-discovery
  was the same account-wide `search/issues` scan the ruling below forbids,
  running under a different flag name; harmonic-forge#686 removed it for
  every lane, so no lane discovers by scanning any more.

  **Lane 3 is covered by the recorded source too, not excluded from it
  (harmonic-forge#691, rescoped).** An earlier revision of this file — and
  of `watch_lane_posts.py`'s own module docstring — called Lane 3's gap an
  accepted design call, on the reasoning that it has no worktree of its
  own and posts no candidate-bearing marker either. The second half of
  that reasoning was wrong: Lane 3's own inbound (`ready-for-l3`, `ae`,
  `sweep`, `ae-and-sweep`) is posted by `l1_post.py`, which is ALSO the
  one place every one of those kinds gets written — so once `kind` and
  `posted_by` are recorded (harmonic-forge#691 AC2'), Lane 3's entries fall
  straight out of the same file Lane 1 and Lane 2 already read from, at
  the same near-zero cost, with no special-casing anywhere. What was
  actually missing was never "Lane 3 has no recordable event" — it was
  "the recorder didn't yet carry enough to tell Lane 3's `ready-for-l3`
  apart from Lane 2's `handoff` on the same file." See "Role: Lane 3"
  below for what this means for Lane 3 in practice.

  **Arm it verbatim, from wherever the session already is** — no `cd` first.
  `git worktree list` only ever sees one repository, so the roots the belt
  should span are named to `--all-worktrees` rather than inferred from the
  working directory (harmonic-forge#594). A named root that is not a repo is a
  hard error, not a warning: a root you asserted and that contributes nothing
  would arm a narrower belt than you asked for.

  **GitHub enriches; it does not discover.** Every `gh`-backed check Lane 1
  runs takes an issue number a worktree, or the bounded Plan-First catch
  above, has already produced — never an independent, issue-number-free
  account-wide scan. The old unbounded repo-wide sweep -- the retired
  account-wide belt sweep -- is retired for Lane 1 entirely, by explicit
  operator ruling
  (harmonic-forge#640): *"the design is to start with the worktrees and only
  use gh for enrichment."* An unbounded scan with no worktree in hand fails
  that framing regardless of which pull loop arms it — see "Role: Lane 1"
  below.

- **Lane 2** — **both halves, in one command.** Naming the shared
  `HRSE2-lane2` checkout does not work: between issues it sits on a detached
  HEAD (`0/1 resolved`), and *during* an issue Lane 2 is required to work in
  `~/Harmonic_Projects/.worktrees/<repo>-<issue>-impl`, never the shared checkout — so the one path a
  static list can name is the one path Lane 2 may not work in.

  But worktrees-**only** is just as wrong, and less obviously so: **Lane 2's
  inbound work has no worktree by construction.** Lane 2 creates
  `~/Harmonic_Projects/.worktrees/<repo>-<issue>-impl` *after* it picks an issue up, so a fresh handoff
  is always in the no-worktree state — this was the belt's entire job for
  this lane (harmonic-forge#596). Lane 1's belt can be worktrees-only because
  other lanes' worktrees *are* what Lane 1 needs to see; that asymmetry is
  load-bearing and does not transfer.

  ```
  python3 ~/harmonic-forge/tools/gh/watch_lane_posts.py --all-worktrees --account-repos vitalharmony,harmonicarchitect --queue-for l2 --watch l1 --interval 300 --deadline-seconds 1800 --workspace kenekted
  python3 ~/harmonic-forge/tools/gh/watch_lane_posts.py --all-worktrees --account-repos vitalharmony,harmonicarchitect --queue-for l2 --watch l1 --interval 300 --deadline-seconds 1800 --workspace leasepal
  python3 ~/harmonic-forge/tools/gh/watch_lane_posts.py --all-worktrees --account-repos vitalharmony,harmonicarchitect --queue-for l2 --watch l1 --interval 300 --deadline-seconds 1800 --workspace vh
  ```

  **`--queue-for l2` catches that inbound handoff through the same
  non-scanning source as Lane 1's plan, above (harmonic-forge#691).** The
  account-wide scan that used to find a fresh `handoff`/`rework` marker on
  an issue no worktree exists for yet is gone, by the same operator ruling
  as Lane 1's bullet above; `l1_post.py` (the tool that posts `handoff`/
  `rework`, and every other kind it posts) records `{repo, issue, kind,
  posted_by}` through the same shared `belt_candidates.py` module the
  moment it posts, and `--queue-for l2` reads it as an additional candidate
  source alongside `--all-worktrees`' own set, pre-filtered to what's
  eligible for `l2`'s queue specifically.

- **Lane 3** — no worktree of its own; watches what is handed to it:

  ```
  python3 ~/harmonic-forge/tools/gh/watch_lane_posts.py --queue-for l3 --account-repos vitalharmony,harmonicarchitect --watch l1 --interval 300 --deadline-seconds 1800 --workspace kenekted
  python3 ~/harmonic-forge/tools/gh/watch_lane_posts.py --queue-for l3 --account-repos vitalharmony,harmonicarchitect --watch l1 --interval 300 --deadline-seconds 1800 --workspace leasepal
  python3 ~/harmonic-forge/tools/gh/watch_lane_posts.py --queue-for l3 --account-repos vitalharmony,harmonicarchitect --watch l1 --interval 300 --deadline-seconds 1800 --workspace vh
  ```

  Lane 3 no longer arms a repo-wide sweep. It is the retired account-wide
  belt sweep (harmonic-forge#659, operator ruling; harmonic-forge#766
  deleted the flag rather than keep it refused at parse time): it
  exhausted the account's shared REST budget twice on 2026-09-14.

  **`--queue-for l3` no longer scans** (harmonic-forge#686). Retiring
  the account-wide sweep removed a flag, not the call: `discover_queue` was
  lane-agnostic and kept issuing the same `search/issues` request per repo per
  cycle for every lane, Lane 1 included. The candidate set now comes from what
  the belt already holds — the issues its own worktrees name (none, for Lane
  3), any `--repo`/`--issues` a human or another lane handed it, **and, since
  harmonic-forge#691's rescope, the recorded source too.**

  **Lane 3 reads the same recorded source as Lane 1 and Lane 2, not a
  narrower one (harmonic-forge#691 AC7').** `l1_post.py` is the one place
  `ready-for-l3`/`ae`/`sweep`/`ae-and-sweep` are ever posted, and it records
  every one of them through `belt_candidates.py` exactly as it does
  `handoff`/`rework` — so `--queue-for l3` picks up a fresh Lane 3 assignment
  the instant it lands, pre-filtered to `QUEUE_KINDS["l3"]` posted by `l1`,
  at the same near-zero cost as Lane 1's and Lane 2's own coverage. This
  reverses what an earlier revision of this file said (that Lane 3's gap was
  an accepted design call): the loss was never structural, only that the
  recorder didn't yet carry enough (`kind`, `posted_by`) to tell Lane 3's
  inbound apart from Lane 2's on the same file. See the Lane 1 bullet above
  for the same mechanism in more detail.

  **What this means for Lane 3 in practice.** Lane 3's worktrees sit on `main`
  between gates and name no issue, so a fresh Lane 3 assignment is now seen
  through the recorded-candidate source rather than by scanning or by waiting
  to be told out-of-band — the operator relaying an issue number, or pointing
  Lane 3 at one explicitly, is still how it gets HANDED a target in the first
  place, but the belt no longer depends on that alone to notice a `ready-for-l3`
  that already landed. A lane that finds its own work by scanning is still the
  thing the ruling forbids; this is a recorded fact from a real post, not a
  scan.

**A monitor that never printed a status line is not proof it is watching
anything.** For `--worktrees` — which now includes **Lane 1's belt**, since it
is worktrees-first — the script reports its resolved target set at startup and
on every change: how many resolved, which did not and why, and explicitly,
never silently, when zero resolved. `--all-worktrees` adds a line per repo
root, because a root that contributes nothing (not a repo, or the *same* repo
as another root) is otherwise invisible inside an aggregate count, and a belt
covering one repo instead of two looks identical to one covering both
(harmonic-forge#590). Lane 2's belt is worktrees-first too, so that guarantee
covers it as well. For `--queue-for` — the Lane 3 command above, and Lane 1's
own bounded `--queue-for l1` — it reports the queued count once at the first
poll, even when that count is zero, and names how many repos it scanned. A
genuinely quiet repo and a dead process must never look the same on the log.

**The repo set is derived, never listed** — `--account-repos vitalharmony,harmonicarchitect`
resolves through `projects.toml`, the onboarded-repo manifest, per **R-0122**
and this protocol's own design note: *"so a new repo is picked up automatically
and an archived one drops out."* Onboarding a repo (R-0340) is what brings it
under the belt; there is no second list to remember. The manifest also carries
each repo's checkout path, which a convention like `<dir>/<repo name>` cannot:
hrse's checkout is `HRSE2`, and harmonic-forge's is `~/harmonic-forge` while its
lane worktrees live in `~/Harmonic_Projects/`.

This is the correction to a first attempt that hardcoded four repos and wrote a
test asserting that list (harmonic-forge#596). Naming them fixed the instance —
the belt did cover four repos — and left the class: *"which repos?"* stayed a
question someone had to keep answering correctly forever, and the test made the
wrong answer permanent. A belt scanning a subset is a partial belt, and it looks
exactly like a whole one.

`--account-repos` is **not** the CWD inference #594 removed. That inferred the
repo set from where the command happened to run, which is why it silently
narrowed. This reads it from a declared manifest, and **fails hard** if the
manifest cannot be read or declares nothing for the account — an empty repo set
reads as "no work anywhere", the one reading this protocol exists to refuse. A
declared checkout that is not present is reported and skipped, not fatal: not
everything is cloned.

**A worktree is evidence work was started, not that it is live.** Abandoned
`~/Harmonic_Projects/.worktrees/<repo>-<issue>-impl` (or legacy `/tmp/…`) checkouts are never pruned, and their branches read
as ahead of `origin/main` forever once main takes the work as a squash merge.
Targets whose issue is closed are therefore dropped and named as dropped —
without that, worktrees-first fails permissively in its own smaller way.

## Refuse before arming anything

**No lane means no protocols, neither one.** If `LANE` is unset, unrecognized,
or disagrees with the worktree this is running in: report which lane was
detected and which was expected, and **stop**. Do not fall back to Lane 1, do
not offer a read-only variant, do not ask.

The hazard is specific: a no-lane session — the kind that files issues and
writes handoffs — arming Lane 1's belt and beginning to move work it has no
authority to move.

Then assert the account identity before the first poll:

```python
from belt_mechanics import assert_identity
assert_identity(account)          # raises IdentityMismatch, loudly
```

A slot authenticating as someone else must refuse rather than return empty.
**Empty and wrong-credentials are indistinguishable to a caller, and silence is
the one signal this protocol cannot interpret.** Live proof at the time of
writing: the `harmonicarchitect` slot authenticates as `vitalharmony`.

## The belt — a push monitor

Poll every 5 minutes. Derive accounts from `gh-as --list` and repos from
`list_repos(account)` at runtime, never hardcoded (R-0122): adding an account
costs `gh-as --init <account>` and nothing else, and an archived repo drops out
on its own. `conscious-architect-core` is archived and absent from every
hardcoded list today **by luck**.

**Dedup is one mechanic with three parts, and each covers the others' failure:**

```
watermark   per repo, advancing ONLY when that repo's own call succeeded
overlap     query from min(watermark, now - K) — covers the seam
seen-set    id<TAB>emitted|primed|pending, primed on a first arm only;
            pending until the line is flushed, re-emitted if never promoted
```

Two of the three lanes lost real work in one session by using only part of this.
Lane 1's bare window lost hrse#1725's test spec. Lane 3's bare watermark lost
four issues twice. Do not simplify it back.

**Verify the filter against a real comment body before trusting it** — every
time it is rewritten, not just at first setup:

```
gh-as <account> gh api repos/OWNER/REPO/issues/comments/ID --jq '.body' \
  | jq -Rs --arg re 'PATTERN' 'test($re; "im")'
```

must print `true`. Lane 1 built a filter from the *prompt's own shorthand*
(`L3S`, `L3P`) instead of from the bodies Lane 3 actually posts (`## Lane 3 Test
Spec`, never abbreviated), and coverage narrowed silently. **Silence is not
proof that a filter works.**

**When replacing a monitor**, stop the old one by its actual task id, then carry
forward every match condition it had unless a drop is stated explicitly.
"Replace" is not "write a new one from the description."

**An empty `TaskList` is not proof the monitor is dead.** Lane 1 armed a
duplicate because `TaskList` said "No tasks found" while an older, more capable
monitor had been running the whole session and later fired from a task id Lane 1
had never seen. Confirm through a real signal before re-arming.

**The belt never pauses, ever — this is deliberate, not an oversight**
(harmonic-forge#638). It exists to catch work while the operator is not
looking; a belt that sleeps until the operator issues a command removes its
own reason to exist, precisely in the window it is the only thing watching.
That is not hypothetical: four Lane 2 plans (H1383, H1771, H1662, H1663) sat
posted and unpicked while nothing surfaced them, which is what
harmonic-forge#618 was filed to fix. Do not re-propose an idle-after-N-ticks
design for the belt on token-cost grounds — **a quiet belt tick already costs
zero tokens.** `Monitor` turns stdout into conversation notifications; every
diagnostic `watch_lane_posts.py` prints on a quiet cycle goes to stderr,
which never reaches the model. Ten quiet cycles cost exactly what zero do.

**What a quiet belt tick genuinely costs is GitHub API quota** — but the
backoff that used to act on it is **retired for the sleep decision**
(harmonic-forge#680), and this paragraph is the correction rather than the
original claim.

The original design doubled the sleep per consecutive quiet cycle, capped at
10x the armed interval. Two things were wrong with it together, and neither
alone:

- **The cap was unreachable.** 10x a 300s base is 3000s inside a Monitor whose
  hard maximum lifetime is 1800s. The process is always killed first, so the
  backoff never levelled off — it just kept doubling until the container died.
- **The first doubling already broke the latency guarantee.** With a 300s base,
  a post landing just after a poll that then sleeps 600s waits ~599s. At a 300s
  base with a 300s latency bound there is **zero headroom**: no cap value and
  no deadline logic satisfies both.

Measured consequence: **2 polls per 30-minute window, then ~20 minutes blind**,
concentrated at the back of every quiet window — precisely when the belt is the
only thing watching. It missed a real Lane 3 spec that way.

So the sleep is now the armed interval, clamped by a deadline the loop holds
(`--deadline-seconds`, derived from the same constant as the Monitor's own
`timeout_ms`). The loop never schedules a sleep it will not live to serve, and
takes a final poll near the end of the window instead of sleeping into the
kill. **Seven** polls per window at a 300s base, worst-case latency 300s — and
that seven is measured, not derived: it comes from walking the real function
(`test_the_window_poll_count_is_measured_not_derived`, poll times `[0, 300,
600, 900, 1200, 1500, 1770]`), and it is one higher than the six the
implementation spec estimated, because the final clamped sleep fits one more
poll inside the reserve before the window ends. Do not restate this figure from
a schedule; the window prints its own measured count when it ends, and that
print is the authority.

The quota concern was real and is not dismissed: the honest saving available
inside a fixed 30-minute container was never the 10x the old cap implied, and
`next_poll_interval()` is kept — tested, with its "cannot express stop polling"
invariant intact — for a future lane armed at a base long enough to have
headroom. It simply no longer decides this sleep. The window's **measured**
poll count is printed when the window ends, rather than a rate derived from a
schedule the process never completes.

## The suspenders — a pull loop

`/loop 30m proactively find work to do`. The wakeup delay must match the cadence
set here literally — not a generic idle-tick default. (It was 10m until
harmonic-forge#1398: a tick that finds nothing is a full model turn, and the
watcher already polls every 300 s, so the loop is a backstop and not the poller.)

**The suspenders are where the token cost actually is** (harmonic-forge#638,
correcting the belt-side idea above): `/loop` wakes the model on every tick
regardless of whether anything happened — a full turn, context and all —
unlike the belt's stderr-only quiet cost. **Arming is fixed at 30m**: the
`/loop` call and the one `CronCreate` it makes are exactly the canonical ones,
and `tools/hooks/enforce_belt_arming.py` denies any other cadence, any other
prompt, and a second arm in the same session (harmonic-forge#659). Back-off is
therefore never a re-arm: on quiet ticks, back off with `ScheduleWakeup` (which
the hook does not govern) toward its 3600s maximum, and reset to the 30m
cadence on any activity. **What a tick reads** (harmonic-forge#1398): the watcher writes one heartbeat
file at the end of every poll (`tools/lane/belt_heartbeat.py`, under
`~/.claude/state/belt/`, one per lane, workspace and `--repo` scope), and a tick
runs `python3 ~/harmonic-forge/tools/lane/belt_heartbeat.py read --lane <lane>
--workspace <workspace>`. Exit 0 means the Monitor is alive and the tick does
nothing about it. Exit 1 (older than two poll intervals, or none) means it may be
dead or expired, and the tick re-arms the Monitor only if `TaskList` shows no live
Monitor task for the belt too, so a tick that lands in the normal expiry-to-re-arm
gap never arms a second one. The heartbeat is liveness only: it is never a lane
action and never resets the afk idle clock.

**Never call `stop`** — no re-arming is ever
required, and no operator action is needed to resume, the identical
guarantee the belt makes for itself above. The two halves therefore share
one shape (back off, cap, reset on activity, never stop), differing only in
what "stop" would have meant for each: for the belt it is unacceptable at
any tick count; for the suspenders it is unnecessary, since backing off to
3600s already gets the cost within one order of magnitude of a genuine
pause (one model turn per hour, not zero) without ever needing to be told
to wake back up.

Each tick runs three checks. **Checks never gate each other**: a cheap
idempotent check runs every tick regardless of what any other check found. Lane
3 lost the same four issues twice — once by reading "not execute-ready" as
"nothing owed," then again by letting that check decide whether the other ran.

1. **What changed** since the last tick.
2. **What do I owe** — for Lane 1, this is the same `--all-worktrees
   --queue-for l1` command the belt already arms (see "Role: Lane 1"), run
   once here rather than left to the persistent Monitor. There is no wider,
   repo-wide form of this check for Lane 1: the original design put an
   unbounded newest-marker sweep here as a backstop (harmonic-forge#590), and
   that backstop is retired by operator ruling (harmonic-forge#640) — an
   account-wide scan with no worktree or queued-plan in hand is independent
   discovery, not enrichment, regardless of which loop runs it.
3. **What have I never answered** — count *my own* posted markers per issue.

**Check 3 is the only one orthogonal to the other two.** Checks 1 and 2 both
read other lanes' output, so they share a predicate; neither asks whether my own
conclusion reached the issue. hrse#1715 carried a live handoff, was assigned by
the operator, was analysed to a correct conclusion — and nothing was ever
posted. Two hours, a one-line thread, while the lane carried it forward as done.

## Standing rules, all roles

- **Queue by default.** A mid-turn trigger with no marker (or the explicit
  `EOQ` synonym) queues behind work in flight rather than interrupting it
  (R-0116) — finish the current task to its normal finish line first. Three
  carve-outs always land immediately regardless: a correction, an answer to
  a question this session itself asked, or stop/abort/halt. `NOW` (R-0355)
  is the explicit interrupt marker — it, and only it (plus the three
  carve-outs), suspends in-flight work instead of queueing behind it. State
  which you chose, in one line, at the moment you decide.
  The same default covers belt events (R-0375): a `queued-for-<lane>` line
  arriving mid-task waits until the current task's status post, in every
  lane; the chat carve-outs do not apply to it, except an event on the issue
  the lane is working now, which is read immediately: it amends the task in
  hand and the belt will not re-offer it. A deferred line is written as an
  open task entry and taken up at the finish line: the belt re-offers every
  queued item at once to a new lane session, but an unchanged item within one
  session only every 4 hours, as a backstop (`offered-<belt_id>.json`,
  harmonic-forge#1007). During a background wait (R-0376) the
  lane may pick up a queued event as read-only work.
- **Quiet ticks produce no chat output** — but **always write a tick record**
  (`TickLog`), including on a quiet tick. A quiet tick that writes nothing is
  indistinguishable from a dead monitor.
- **The belt reads threads through the shared copy** (`gh_read.thread`,
  harmonic-forge#2168), which picks REST or GraphQL by what is left of each
  budget. One GraphQL query confirms up to 100 threads. The copy only saves
  calls: a thread that it cannot give, for any reason, is read over REST in the
  same check, and is held for the next one only when that fails too. Everything
  else on a timer is REST-only (R-0019). The counter in `belt_mechanics` records both
  budgets and the threads that cost no call, and `belt_report` shows them.
- **Name the question a tool actually answers** before treating its result as
  dispositive. Every one of Lane 3's expensive misses was a correctly-functioning
  signal answering an adjacent question.
- **Re-fetch before naming any next action.** Lane 2 told the operator to push
  four branches already on the remote at its own SHAs. In a protocol whose
  premise is concurrent lanes, an hour-old fact is not a current fact.
- **Staleness presents as a healthy checkout.** Before quoting source as
  current: `git rev-list --count HEAD..origin/main`. A worktree 114 commits
  behind has a clean `git status`, no divergence, and nothing to rebase.
- **Lead with what the operator must do.** If that is nothing, say so and stop.

## Role: Lane 1

**Belt pull source: the live worktrees** (`--all-worktrees`). That set bounds
discovery to work that exists. GitHub is then read to enrich an issue a worktree
has already named — it is not the place candidates come from.

**No unbounded backstop.** Lane 1 has no repo-wide sweep. The original design
(harmonic-forge#590) put one in the suspenders' pull loop as a backstop for
exactly what the belt structurally cannot see — handoffs that predate it,
anything its filter misses, issues whose state changed with no new comment —
and harmonic-forge#618 gave it its own flag once
`--queue-for l1` came to mean the same bounded thing it means for every other
lane. **That backstop is retired by explicit operator ruling (harmonic-forge#640):**
an account-wide scan with no worktree or queued-plan in hand is exactly the
independent-discovery case the operator's own framing excludes, regardless of
which loop arms it or how narrow its own internal reasoning was. **The accepted
gap this leaves is wider than "no new comment"**: `--queue-for l1` runs
`discover_queue`, which admits only `QUEUE_KINDS["l1"] = ("plan", "spec",
"gate-result", "completion", "blocked")` (Lane 2's `completion` and `blocked`
since harmonic-forge#1891) — so on an issue with no live worktree and no
recorded candidate, every other inbound marker is uncaught, not only a silent
state change. A `gate-result` BLOCKED, a `## L2 Finding`, or a `discussion` on
such an issue goes unseen by Lane 1's belt
until something else surfaces it (the operator, a different lane's own belt,
or Lane 1 re-arming after noticing); it is not compensated for with a wider
scan. EOQ (R-0375) does not defer these comment-watch events: they are emitted
once, so deferring one would hold the work only in a chat sentence. The retired sweep
really does filter nothing — no precedence table, no exclusion list, newest
wins outright — which is exactly the property that makes it too broad to run
unbounded.

**The lane belts are a different mechanism, and the difference matters.**
Lane 1's only live `gh`-backed check, `--queue-for l1`, runs `discover_queue`
instead — the same function `--queue-for l2` and `--queue-for l3` run. It does
*not* mean "the newest eligible marker wins". It means **the newest
non-finding comment must ITSELF be Lane 1's and of an eligible kind**, so a
newer ineligible comment *evicts*:

```
discover_queue l3  [ready-for-l3]        -> {1530: 'ready-for-l3'}
discover_queue l3  [ready-for-l3, disc]  -> {}          # discussion EVICTS
discover_queue l3  [ready-for-l3, find]  -> {1530: 'ready-for-l3'}  # finding does not
```

| filter | applies to | why it exists |
|---|---|---|
| `QUEUE_KINDS[lane]` | `discover_queue` only | the newest comment must be a kind this lane owes work on. Eviction is the point: posting anything else clears the queue, which is what makes it self-clearing with no "done" bookkeeping |
| `_is_l2_finding` | `discover_queue` only | harmonic-forge#580 AC1. Without it a `## L2 Finding` after a `ready-for-l3` marker made the newest comment Lane 2's, evicting a genuinely queued issue from Lane 3's belt |
| `discussion` removed from `QUEUE_KINDS["l2"]` | `discover_queue`, Lane 2 | measured: 63 issues whose newest post-`l2.done` marker was a `discussion`, none actionable. Removing it lets those evict rather than linger |

**Do not "simplify" these away.** An out-of-family review caught exactly that
proposal: deleting `_is_l2_finding` reintroduces #580's false retraction. Each
filter is here because something was lost without it.

**Which mechanism you are debugging decides the answer.** An issue missing from
`--queue-for l1`/`--queue-for l2`/`--queue-for l3` is almost always eviction by
a newer ineligible comment — not "nothing was posted", and not evidence that a
wider scan is owed. `HRSE2/.claude/skills/sprint-plan/scripts/lane_state.py`
models the per-issue
state machine explicitly and is the better thing to read when the belt's answer
is surprising. (HRSE2-local: that path does not resolve from the other repos
this skill is linked into.)

**This rule is only total if Lane 1 posts a `kind=discussion` when it decides an
issue needs nothing.** Otherwise that issue is re-offered every tick, and the
`AskUserQuestion` becomes a nag.

**After a Lane 3 PASS that Lane 1 has independently re-verified live: merge and
close directly** (R-0351, the explicit carve-out this line implements — Lane 1
only, PASS only, independent re-verification required). Do not present it as a
decision needing approval; narrate it after the fact. One carve-out — an issue
labeled `data-migration` cannot close without the migration actually running or
an explicit `migration-abandoned` decision, and `block_data_migration_close.py`
enforces that regardless of PASS.

**An agreed decision is not "pending."** It is completed-but-unexecuted, and it
does not wait behind a newly-opened item. "1 agreed" sat unexecuted for multiple
turns while item 2 was investigated.

**A FAIL is Lane 1's to review (harmonic-forge#1099).** Every non-PASS,
non-BLOCKED gate result (FAIL, a heading/lead conflict, or an unreadable
verdict) queues as `queued-for-l1 kind=gate-result owes=fail-review`, or
`owes=sticky-wicket` when `_sticky_wicket_owed` holds (`owes=sticky-wicket-xf`
on a repeat fire, harmonic-forge#1736), whoever posted it
(`QUEUE_ANY_POSTER_KINDS["l1"]`). Lane 1's comment watch also prints it
whoever posted it (`_fail_owed_to_l1`), as the primary channel: Lane 1's belt
watches only l2 and l3, so a FAIL stamped `LANE1` or `LANE-unset` would
otherwise reach it only through the newest-marker-wins queue. Lane 1's own
post (a rework, a verdict) drops it from the queue; the rework then queues to
Lane 2 as `owes=fix`.

Parameters: overlap `K` to be set from the first week's tick log · no session
lock (Lane 1's belt does not mutate a shared worktree).

## Role: Lane 2

Fires on `handoff`, `rework`. Silent on `ready-for-l3`, `ae`,
`sweep`, `ae-and-sweep`, `spec`, and every `gate-result` — that is the Lane 1 ↔ Lane 3
channel. Lane 2 takes work only from Lane 1 (R-0207, harmonic-forge#1099): a
FAIL goes to Lane 1, and Lane 1's `rework` is what reaches Lane 2. Since harmonic-forge#851 the comment-watch enforces this itself:
`watch_lane_posts.KIND_OWNER` maps each kind to the lane that owes the next
step, keyed on `kind=` and never on `posted-by`, and a belt prints only its own
lane's kinds plus unowned ones (`discussion`, which carries a Plan-First
ratification, and any kind the table does not know). No gate result reaches
Lane 2 on either channel: the any-poster exception and the comment-watch
override that once delivered a FAIL to Lane 2 are Lane 1's now (Role: Lane 1).
(`discussion` was removed from `QUEUE_KINDS["l2"]` in
harmonic-forge#570 — R-0337/`lane-shorthand.md` measured 63 issues on
`vitalharmony/hrse` whose newest marker after `l2.done` was a `discussion`,
none of them actionable — so it never queues.)

**A `plan-first=true` handoff renders as `owes=plan` in the event line**
(harmonic-forge#851), as does a handoff whose footer has no `plan-first` field
(fail-safe). Only `plan-first=false` renders `owes=implement`.

**Run diagnostics from a freshly provisioned per-issue worktree off
`origin/main`**, never the long-lived lane worktree.

**When an issue is deleted or dropped, purge its open items explicitly**, and
quote issue *numbers* rather than topics when carrying an item across. A deleted
plan contaminated a comment on a different issue fifteen minutes later — adjacent
numbers, similar titles.

Lane 2 does not push, open PRs, merge, close, file issues, or execute write-tier
paths (R-0157, R-0350).

Parameters: `K` = 90 minutes (measured, no observed failures) · no session lock ·
tick log at `~/.claude/state/belt/ticks-<belt_id>.jsonl`.

The tick log path was missing from this line alone — Lane 1's and Lane 3's both
had one — so a compliant Lane 2 could neither write the record `:360` mandates
nor report the path `:529` requires without inventing a location
(harmonic-forge#685). It is written by `watch_lane_posts.py` itself and keyed by
`belt_id`, so every role's path derives the same way and no role has to be told
its own separately.

## Role: Lane 3

**Two checks, every tick, unconditionally — neither gates the other:**

- **Check A — spec owed.** Newest `kind=ready-for-l3` with no spec of mine after
  it on the thread means a spec is owed *now*. Do not wait for a sweep or an AE;
  neither exists until the spec does. The belt prints it as
  `queued-for-l3 kind=ready-for-l3 owes=spec` (harmonic-forge#851), which is
  equivalent to `Spec H<N>` (R-0220).
- **Check B — execute ready.** `mise run gate-checkout <branch>` **first**, never
  assumed still-current from a prior tick. The belt prints it as `owes=gate`
  (a newest `sweep` or `ae-and-sweep`), with R-0208's posted AE as the trigger;
  a bare `ae` prints `owes=sweep-missing`, and Lane 3 reports `L3B`.

The per-event steps are `SKILL.md` rule 9's table, which
`test_belt_skill_matches_table.py` keeps equal to `watch_lane_posts.OWES`. The
comment-watch prints Lane 3 only the kinds it owes (`KIND_OWNER`): `ready-for-l3`,
`ae`, `sweep`, `ae-and-sweep`, plus `discussion` and unknown kinds.

**Check C (harmonic-forge#629) — did a FAIL/BLOCKED verdict ever get a
response? — is retired (harmonic-forge#766), not merely undocumented.** Its
only implementation (the repo-wide unanswered-verdict scan) was the same
retired account-wide sweep mechanism as Lane 1's (harmonic-forge#640/#659),
and harmonic-forge#766 deleted it rather than keep a per-tick stub with
nothing behind it. A `FAIL`/`BLOCKED` verdict with no later reply is now
caught only by whatever surfaces it through `--queue-for l3` or a human
noticing — there is no belt-tick backstop for it. If this gap matters again,
file a fresh issue for a bounded replacement; do not hand-roll the repo-wide
scan this same retirement exists to prevent.

B runs regardless of what A found: a spec posted on an earlier tick can have
its AE and sweep land on any later tick, and only B sees that.

**Lane 3 takes the session lock** — its belt and loop both run `gate-checkout` in
one shared worktree, so two ticks landing together corrupt a checkout. One lock
per session, not per account: work for two accounts still runs in one worktree.

**Flag an AE carried forward across a sticky-wicket reforge** (R-0209). A routine
fix-and-repush after a FAIL is the legitimate carry-forward and needs no flag.

**Lane 3 can only write to `~/Harmonic_Projects/testplan/`.** Anything this skill
tells Lane 3 to write elsewhere lands there silently — which is what happened to
its own prompt dump. The tick log path is a parameter for exactly this reason.

Parameters: `K` to be set from the first week's tick log · session lock at
`~/Harmonic_Projects/testplan/poll.lock` · tick log under the same directory.

## Report when armed

Name the monitor's task id, the loop's job id, the account(s) and repos derived,
and the tick log path. Then stop.
