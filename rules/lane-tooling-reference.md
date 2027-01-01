# Lane tooling reference — derived states and grant mechanisms

Reference for whoever works on `lane_state.py`, `l1_post.py`'s footers, or a
grant keyword's hook. Moved out of `rules/lane-shorthand.md`
(harmonic-forge#909, harmonic-forge#1775,
harmonic-forge#2052) to keep the always-loaded context
under its ceiling. Deliberately **not** in `sync_rules.py`'s
`UNIVERSAL_RULE_FILES`, so no session loads it whole; it lives under `rules/`
so `check_rule_drift.py` keeps checking its R-ids. A prompt whose first line
is a grant line (BATCH, IMC, FORCE, PARK, SCAN, UI) gets that keyword's
section below from `tools/hooks/grant_reference.py`. The rules a lane must
follow unconsulted are in `lane-shorthand.md` and `3-lane-protocol.md`.

## Derived lane states — `lane_state.py`'s vocabulary

Not operator shorthand. These are the states
`tools/gh/lane_state.py` in harmonic-forge **derives** from an issue's
posted comments, and they live here for the same reason the tokens above do:
one canonical table, because two copies is how the vocabulary drifted.

Every state carries a **stable machine key** alongside the display string
(hrse#1590). Consumers switch on the key; the key never contains an issue
number or prose, so the display string stays free to be reworded.

| Key | Display string | Meaning |
|---|---|---|
| `blocked.no-tier` | `blocked: no Tier` | the board `Tier` field is unset, so `l1_post.py` will refuse the handoff |
| `blocked.dependency` | `blocked on <target>` | an open dependency |
| `blocked.lane` | `blocked: L<N>B, see thread` | a lane reported BLOCKED |
| `no-handoff` | `no handoff` | nothing posted yet |
| `handoff.posted` | — | timeline-only; folds into a `ready.*` state |
| `ready.plan` | `ready: Plan H<N>` | Plan-First declared; Lane 2 owes a plan |
| `ready.implement` | `ready: Implement H<N>` | Lane 2 owes the implementation |
| `plan.posted` | `plan posted, awaiting L1` | Lane 1 owes a ratification |
| `spec.posted` | `spec posted, awaiting L1` | Lane 3's test spec is up, awaiting approval |
| `implemented.awaiting-gate` | `implemented, awaiting gate` | Lane 2 done, unauthorized |
| `gate.ae-without-sweep` | `AE posted, L1 owes the sweep` | **R-0208 partial transition** — see below |
| `gate.executable` | `authorized, gate executable` | AE + sweep, or that pair carried forward (R-0209) |
| `gate.pass` | `gated` | Lane 3 passed |
| `gate.fail` | `FAIL, Lane 1 owes the rework` | Lane 3 failed; Lane 1 reviews it (R-0207), and its belt carries it, so no operator trigger |
| `l1.rework` | `L1 asked for rework, back to L2 → Fix H<N>` | Lane 1 asked Lane 2 for more work on the branch — a correction, or what a rebase needs beyond the rebase (R-0390). The trigger Lane 2 acts on; `gate.fail` renders none since harmonic-forge#1099 (hrse#1609) |
| `unknown` | `unknown` | the fail-loud default |

<!-- R-0331 -->
`gate.ae-without-sweep` is an **abnormal partial transition, not a waypoint.**
R-0208 makes the AE and its gate-readiness sweep one atomic action — same
turn, sweep strictly after — so an AE standing alone means the pair did not
complete. The sweep is **Lane 1's** to post (`testing-gate.md` rule 3), and
the state names Lane 1 as the owner because R-0128 exists precisely because
that step was being skipped silently.
<!-- /R-0331 -->

<!-- R-0332 -->
`gate.executable` covers both the fresh AE+sweep pair **and** the same
authorization carried forward onto a new SHA by a `ready-for-l3` after a FAIL
(R-0209, implemented in `check_lane3_ready.py`'s `carry_forward()`), which
requires a Lane 3 PASS or FAIL report on a SHA gated under the authority
(its own, or that of a `ready-for-l3` that itself carried it) between the
authority and that `ready-for-l3` (harmonic-forge#1694). A state
model that demands a fresh AE after every FAIL marks correctly-authorized work
as blocked on the most common cycle in the protocol.
<!-- /R-0332 -->

<!-- R-0333 -->
Authority is the `l1-post` **footer**, never a heading. `kind=` is stamped by
`l1_post.py` only after it has validated the body; a heading is prose anyone
can type into any comment, and the protocol already warns that an AE posted
through ordinary discussion "reads correctly to a human but is invisible to
Lane 3's own spec/AE fetch". Headings are a cross-check: where a footer's
mandated heading is missing, the transition is still derived but marked
`validated=False`, so the disagreement is **reported, not silently resolved.**

`l2_post.py` now covers `L2S`/`L2D`/`L2B`/the `finding` kind, and every kind
it posts carries the same footer, `posted-by=LANE2` included (harmonic-forge
#583) — this paragraph previously said `l2_post.py` covered only
`L2P`/`L2D`/`L2B` with no footer at all, which stopped being true the moment
#583 landed and was corrected here rather than left for the next reader to
trust and build heading-only detection against, again.

The Lane 3 Test Spec and Lane 3 Gate Results are unaffected by #583 (a
different tool, out of that issue's scope) and are not re-verified by this
edit — treat their footer status here as unconfirmed rather than assume it
tracks this paragraph's l2_post.py correction.
<!-- /R-0333 -->

<!-- R-0334 -->
A marker **quoted as evidence never counts as a transition.** Fenced blocks
are stripped before any marker is read — footers included, since `l1_post.py`
never emits one inside a fence. Found live: hrse#1590's own plan comment
tabulates another issue's footers as evidence, and reading the raw body put a
`gate.fail` on a thread that had never been gated.
<!-- /R-0334 -->

## `kind=rework` — why a request for work is not a discussion

<!-- R-0337 -->
**A Lane 1 comment asking Lane 2 for more work on an existing branch is posted
with `--kind rework` and `--rework-kind correction|rebase|relay`, never as ordinary discussion.**
`relay` (harmonic-forge#1354) is a step the handoff planned that only Lane 1 can
enable (a push, a CI render), with no change asked of the work; it counts as no
sticky-wicket round and raises no route floor. `rebase` is only for a branch that
needs more than a rebase, which Lane 1 does itself, conflicts included (R-0390):
its `**Beyond the rebase:**` lead line names what, and it is no sticky-wicket
round either (harmonic-forge#1359). `_Markers.newest()`
excludes `discussion` by design — on its own it is Lane 1 talking, not a lane
transition — so a rebase request posted that way left the row still naming
Lane 3 while Lane 2 owed the work and nobody had been told (hrse#1609; observed
live on hrse#1578 and hrse#1606).

**Inferring it from a discussion instead was measured and rejected.** Across
every thread on `vitalharmony/hrse`, 63 have a post-`l2.done` discussion as
their newest marker, and **none of them is a request for work** — they are
closing notes, merge confirmations and gate sign-offs. Treating a newer
discussion as "Lane 2 owes work" would have been wrong 63 times out of 63 on a
model whose contract is fail-loud.

The trigger it renders is `Fix H<N>`: re-read the issue and do the work on
the branch. A gate FAIL renders no trigger, because Lane 2 takes work only
from Lane 1 (R-0207); the key stays `l1.rework`, distinct from `gate.fail`.
<!-- /R-0337 -->

## `l1_post.py`'s open-PR exemptions

An `ae` needs an open PR for its branch, with two exemptions: a grant AE citing R-0374 at the `origin/main` tip (harmonic-forge#858), and a **post-merge read-only** AE (harmonic-forge#1494) carrying one `**Post-merge read-only:** <reason>` line for a Tier R spec (`--spec-comment`) at a SHA on `origin/main`, with no `--prod-run` and no `--ack-no-pr-required`; it records `merged-to-main (read-only)`, and a claim that does not qualify is refused naming why.

## `BATCH` — pre-authorize a multi-issue merge pass

**What is automatic and what is not** (harmonic-forge#502). Until that issue,
"pre-authorizes" was not true unaided: nothing parsed the keyword, so the
authorization only existed if the assistant session remembered to run
`authorize` itself — and an unattended batch stalled for hours because no
session had.

<!-- R-0341 -->
Typing `BATCH` followed by issue keys on one line creates the authorization
automatically, on `UserPromptSubmit`, before the turn's first tool call — two
merge targets per key, 12-hour TTL. Keys are read to the
end of that line, so a sentence works: `BATCH these tooling issues F495, F497,
F500` authorizes all three. Lowercase "batch" in prose authorizes nothing.
It grants merges only, never a close target (harmonic-forge#612): a batched
issue closes by an explicit close command after its merge
(harmonic-forge#911). In forge, GitHub also needs the grant on record:
`python3 tools/gh/merge_grant.py sync` posts it, and `merge-record` stays pending
without it.
<!-- /R-0341 -->

<!-- R-0486 -->
Typing `/release X.Y` alone in a message, in a forge checkout, also approves one
merge: the PR from forge's own branch `release/X.Y.0` into `main`, while it changes only
`release-notes/vX.Y.0.md`, `README.md`, `docs/ROADMAP.md`, `docs/ide.md` and
`infographic/machine.html`. It lasts 12 hours, typing it again renews it, it ends when a PR from
that branch has merged, and it grants no close and no BATCH
lease. CI and the pinned merge form still apply (harmonic-forge#2150). GitHub also needs this
approval on record: `python3 tools/gh/merge_grant.py sync` posts it on the PR for the head it was
checked at, and `merge-record` stays pending without it.
<!-- /R-0486 -->

<!-- R-0342 -->
A `gh pr merge <PR#>` still needs its PR linked to the issue — the command
carries no issue number, so nothing else can resolve it. `link-pr` has no
automatic caller, and a missing call costs one Ask prompt per merge. When a
merge is refused, the prompt now names which of the four states applies:
no authorization, expired, already consumed, or PR not linked.
<!-- /R-0342 -->

**Standing a grant down, and how the state file's own size is bounded**
(harmonic-forge#567). `python3 tools/hooks/batch_auth.py revoke <KEY> [<KEY>
...]` marks every unconsumed target on the named key(s) `consumed`, with
`consumed_by: "revoked-<ISO timestamp>"` — it never deletes the entry, so the
`EXPIRED`/consumed-state diagnostics stay truthful rather than reading as
though nothing was ever authorized. It is a no-op, not an error, on a key
that does not exist or whose targets are already all consumed — standing
down a batch that mostly landed is the normal case. `authorize()` and
`top_up()` each prune entries expired more than `PRUNE_GRACE_HOURS` (7 days)
ago, on every call, inside the same lock — never as a separate sweep, and
never touching a still-live entry — so the state file no longer grows
without bound the way it did before this issue (60 keys / 47 expired / 18
days of unpruned history at filing time).

While an authorization is live with unconsumed targets, `block_batch_stop.py`
refuses to end the turn — a batch that stops to be told "keep going" has
already cost what BATCH exists to save. A turn that asks a genuine question is
always allowed to end.

**Two mechanical gotchas, both found live, both costly to rediscover:**
- `authorize()` grants merge targets only and raises on a close action
  (harmonic-forge#612), whatever the caller passes.

This mechanism is scoped to `gh pr merge` only. It does not
touch, and was never meant to touch, any other permission-gated action.

The line reads no flags. `tools/hooks/batch_auth.py` (harmonic-forge#336, reforged after a live
gate FAIL and further fixed in harmonic-forge#356) is the mechanism; its docstring holds the full
design, the documented permission-precedence reasons the first version did not work, and known gaps.

## `IMC` — per-issue waiver of the Tooling Exception review

Each IMC key is a BATCH key too: BATCH grants the merge, and the waiver opens R-0415's verified close.

<!-- R-0384 -->
The hook records a waiver (`~/.claude/state/imc/<KEY>.json`, 12h to start a
run) only for an operator-typed line passing BATCH's filter and R-0117,
`LANE=1`, a `vitalharmony` key, and a `tooling-exception` label read; each
refusal is named in its receipt and never touches the BATCH grant. The run
cuts `feat|fix/<N>-…`, runs `python3 tools/gh/imc_waiver.py record --key
<K>` (writes a pending receipt, posts and refetches `## IMC waiver — <K>`,
then marks the receipt recorded; a retry completes a crashed run),
then kill checks, `preclose-check`, the `preclose-inspected` label, a PR
titled `… (<repo-slug>#<N>)` with no closing keyword, merge, deploy. While
the receipt exists (an unparseable one counts), `preclose_check.py` forces cross-family and refuses
`--force`, `--allow-dirty`, `--reforge`, `--cluster-verdict --force`,
`--not-triggered` and the in-family fallback; `--plan` refuses a live record
with no receipt. A refusal, survivors at the pass limit, a failed
cross-family call, red CI, a conflict or an open dependency is an IMC stop:
end the turn with the operator's decision. Its exit is `imc_waiver.py end --key
<K> --reason "<text>"`, after which R-0229 is owed. R-0229 is waived, never
claimed satisfied. Like BATCH, IMC trusts the operator-typed line and the session:
the receipt and the public `## IMC waiver` comment are an audit trail, not
proof against a session that can write files.
<!-- /R-0384 -->

## `FORCE` — the operator's preclose override

The grant is recorded only in a LANE=1 session.

<!-- R-0418 -->
The hook writes one grant per issue (`force_grant.py`, 1h TTL) only for an
operator-typed first line passing R-0117; a later FORCE line replaces the
grant and its receipt names the one replaced. An unknown mode, a reforge
or route with no SHA or a malformed one (a route needs all 40 hex), or a
cluster with a SHA refuses and writes nothing. A route grant releases only the route recheck, never a
preclose refusal, and is spent before the merge runs, so a merge that does
not then run needs a new line. It binds the head, not the PR's base, so a
base changed after the line releases the changed diff: an accepted residual. Each override requires and consumes the grant of its own mode: a
plain grant never authorizes `--reforge` or a cluster bypass, and a grant
bound to another head refuses. A grant written before harmonic-forge#1174
has no mode and is plain. `--cluster-verdict --force` reserves its grant
only after every validation, so a mistyped comment URL never spends it.
A rebase grant is spent last, never on a refused or reviewed head (#1756).
A ci-outage grant needs all 40 hex too, and releases one AE at that SHA,
beside its `check-full` receipt, while CI is pending or absent (#1565): never
a PASS and never a merge.
The grant file and the public comment are an audit trail, not proof
against a session that can write the grant store.
<!-- /R-0418 -->

Before handing over a `FORCE` line, run the call it would authorize with
`--force-probe` added (R-0419): it meets every refusal the forced call would,
and stops at the first write, grant consume or panel print (harmonic-forge#1938).
Its report says only that `preclose_check` would accept the forced call and
whether the grant's binding to this head was checked for that mode; whether
the line records is the Stop hook's dry run of the operator-directive line
(harmonic-forge#1639). A plain `--complete` probe whose findings leave a
hostile-author survivor names each one, exits non-zero and omits the accepting
line, because the forced pass would record a head the merge gate still refuses;
a reforge probe names them and still accepts (harmonic-forge#1880). An unforced
`--complete` runs its `--dry-run` first: that lists every defect in one run and
records nothing, and a clean one is the call's precheck. A `BATCH` line (with or without `IMC`) and the six
lane-trigger lines (`Plan`, `Implement`, `Fix`, `Spec`, `AE`, `close` + key)
also go in their own `operator-directive` block, checked the same way
(harmonic-forge#1651).

## `PARK` — the operator lets an open issue leave a lane's task list

<!-- R-0421 -->
The hook writes one grant (`tools/hooks/park_grant.py`, 1h TTL) only for an
operator-typed first line passing R-0117 in a LANE-set session, bound to that
session and that key. It is for an open issue in the current release: a
future issue's entry (`tools/hooks/tasklist_hold.py` rule 8) leaves without
it. It lets the session complete or delete the issue's last task-list entry
once, which R-0413 otherwise holds until the issue closes; the hold consumes
it, reads only the issue's milestone, and denies while an entry update is
still owed for the key, keeping the grant. Parking writes nothing to GitHub.
The issue comes back by the session's own next post, merge, PR or close on
the key (Stop then requires an entry carrying it), or by the belt. A grant spent on a
TaskUpdate that then fails is gone; type `PARK <KEY>` again. The grant file
is an audit trail, not proof against a session that can write the grant
store.
<!-- /R-0421 -->

## `RESUME` — the operator restarts a session after `/clear`

<!-- R-0472 -->
The hook writes nothing. Its receipt names the resume note, carries no belt
command and ends with a reminder of R-0419 and R-0432, which it does not
change. This section is the only copy of the steps, run in order:

1. Except in Lane 3, read `~/Harmonic_Projects/operator-memory/MEMORY.md`
   and the latest resume note for this lane and repo (with no LANE, the latest no-lane note for the
   letter's repo, or the latest no-lane note when no letter is typed).
   Lane 3 reads the file named by its receipt, `<projects root>/testplan/lane3-resume.md`,
   instead of the index: one undated file for every repo, overwritten in full at
   each save and never deleted, with each item naming its repo.
   Rebuild the task list from its current-state section, and re-verify every
   blocker live.
2. (LANE set) Run belt-and-suspenders per its skill, unchanged. If the
   loop's `CronCreate` is refused as already armed (harmonic-forge#1843), adopt the job id the
   refusal names, and never `CronDelete` it. The refusal's own advice to
   `CronDelete` and re-arm does not apply here: the job it names is this
   session's surviving loop. Make no Monitor call when the
   plan prints `plugin_monitor`. A `reaped` field is expected: `belt_plan.py`
   stops this session's earlier-conversation watcher (harmonic-forge#1844),
   and the Monitor call re-arms it.
3. Report one line each (items rebuilt, belt task id, loop job id adopted or
   new), then stop. RESUME lists no orphans and stops none (step 2's reap
   touches only this session's own earlier watcher): the daily
   `forge-orphan-reap.timer` reports them (harmonic-forge#1181).

The letter is the repo's issue prefix from `projects.toml` (the F in F1949),
and the hook resolves it there; an unknown letter, or one whose entry has no
repo, is refused. The letter picks only the resume note; in Lane 3 it does
not change the file. It never reaches `belt_plan.py`. Lane 1 must name a
letter, since Lane 1 sessions split by repo; a bare `RESUME` there is refused with the letters
listed. A letter that is not this checkout's repo is not refused; outside
Lane 3, it reads the other repo's note.
<!-- /R-0472 -->

<!-- R-0489 -->
A resume note holds one `## Current state` section, rewritten in full at each
save and never appended to, in about 8,000 characters at most. It keeps
"Waiting on Marc", carried forward and checked live. Dropped history worth
keeping goes to a separate file marked superseded, for searching only.
<!-- /R-0489 -->

## `SCAN` — the operator allows one bounded gh scan

<!-- R-0427 -->
The hook writes one grant (`tools/hooks/scan_grant.py`, 2h TTL) only for an
operator-typed first line passing R-0117, bound to that session, repo and
scope. `tools/gh/bounded_scan.py` is the only sanctioned scan route: it needs
that grant, reads the REST core and GraphQL budgets, refuses a scan that would
cross the REST floor or whose REST budget is unknown, reuses a snapshot under
15 minutes old, refreshes an older one with ETag conditional requests, and
writes a receipt for every run. The gh shim admits a `bounded_scan` call only
in that tool's own GET shape, under a live grant for that repo. The
`gh_scan_override` touch file stays as the emergency fallback. The grant file
is an audit trail, not proof against a session that can write the grant
store.
<!-- /R-0427 -->

A `milestone=<number>` scope reads open issues; `milestone=<number>:all` or
`milestone=<number>:closed` reads those states (harmonic-forge#1939).

## `UI` — the operator's approval of a rendered-UI change

<!-- R-0420 -->
The hook writes a pending grant (`ui_grant.py`) only for an operator-typed
first line passing R-0117 in Lane 1. A plan grant never expires: the next
handoff on the key or Lane 1's belt posts it once the issue exists; it drops
on a PR or another author's issue at that number, or a closed or moved issue.
`UI <KEY> drop` removes a pending entry, never a posted record (the belt
confirms an attempted post). The re-owe runs where the line was typed or the
key's lane1 task is. An unfiled number's grant lands on whatever issue is filed
there. A merge grant stays pending 7 days; `ui_grant.py record` posts
it. Every vitalharmony handoff carries `**UI change:**` (`none`, or
what is replaced and what goes away); a declared change needs the plan
record. The gate is the PR's required `ui-approval` status, written from
the default branch: a PR changing the corpus, the version file or the font
pin passes only with a record for its head digest. Nothing is spent;
BATCH, R-0351, R-0415 and `close` approve nothing here. Order: plan grant,
handoff, Lane 2 renders and bumps, Lane 1 shows `ui_version.py diff`, digest
line, record, status green, Lane 3, merge. A new head digest needs a new line.
<!-- /R-0420 -->

## Retired tokens

**`L2P`** — formerly "Lane 2 posted its plan, plan-first issues only."
Superseded by `L2S` (operator, 2026-08-16). Not kept as an alias: two tokens
for one state is the ambiguity this consolidation removes. A legacy `L2P` in
an older issue thread reads as `L2S`.

Note `L2S` carries **no** "plan-first only" scoping — `L3S` never had any, and
the two are now the same form. It applies wherever Lane 2 produces a spec for
review.

### `L2B` is the one real blocked-token shape for Lane 2 — not `L2F`

Confirmed live, harmonic-forge#583: `tools/gh/l2_post.py`'s own heading map
has only ever minted `L2B` (never `L2F`) for `--kind blocked`, and it is
exactly the `L<N>B` row of `rules/lane-shorthand.md`'s table, applied to
lane 2. `L2F` is not a token that table defines anywhere. It appears only in a
consuming project's own copy of the lane-status-shorthand table (HRSE2's
`.claude/rules/hrse2-extended/lane-protocol.md`, a different repo) — a stray
that copy should correct to `L2B` to match `rules/lane-shorthand.md`, the
declared authority, and a consuming project's copy is not supposed to diverge
from it. Not corrected here: fixing another repo's file is out of this
issue's own declared scope (`harmonic-forge/tools/gh/` only).

## Repo prefix set

<!-- R-0122 -->
The source of truth is the account's repos **with archived ones excluded** —
`gh repo list <account> --json name,isArchived`. `conscious-architect-core` is
archived and therefore has no prefix.
<!-- /R-0122 -->

- A repo archived later **drops out automatically**; no doc edit needed.
- A repo added later **has no letter** and must be assigned one explicitly.
  The rule covers removal, not creation — anything consuming this should say
  so rather than silently emitting an unprefixed number.

### `K`, `Y`, `D` and `P` point at other accounts — never treat empty as absent

Every `vitalharmony` prefix resolves by prepending the owner. `K`, `Y`, `D` and `P` do
not: they are **different accounts with separate credentials**, and credential
isolation across engagements is a standing rule.

The failure mode is specific and quiet. A session holding vitalharmony
credentials that queries `K123` (or `Y123`, `D123`) receives an **empty result, not an error** —
verified live: `gh repo list harmonicarchitect` returns nothing under
vitalharmony auth. It will conclude "no such issue" rather than "wrong
credentials."

**Never treat an empty result on a cross-account prefix as absence. Fail
loudly and say which account was queried.**
