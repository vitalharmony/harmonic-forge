# Universal Lane 1 (Blueprint) Directives (ALL PROJECTS)

Role requirements for whoever fills Lane 1, independent of which tool is
assigned. *Claude Code is the reference implementation this file is
written against — an operator assigning a different tool to Lane 1
follows the same requirements below, via that tool's own equivalent
mechanism. Claude-Code-specific mechanics (memory system, CLI tool-use
safeguards) live in `universal-claude.md` instead.* Combine with
`universal-agent.md` (all agents), the project's own `CLAUDE.md`, and
`3-lane-protocol.md`.

## Current lane assignment (harmonic-forge#113)

**The Gemini CLI is retired (harmonic-forge#1113)**, after its elimination
as a lane tool on 2026-08-31: it cannot authenticate, and no launcher, policy
or cross-family call can select it. Lane 1 is Claude Code; Lanes 2 and 3
accept Claude Code or Codex.

As of this writing, Lane 1 is filled by Claude Code. **Lane 2 and Lane 3
both accept either Claude Code or Codex** — confirmed live, hrse#327,
2026-08-15: a Lane 3 gate ran under a Claude Code CLI session
(`AI_AGENT=claude-code_*`), not Codex, updated from the prior single-tool
note (which said "both filled by Codex," now stale). The `LANE_CLI`
mechanism (harmonic-forge#179, moved to the shared
`tools/lane/_cli_launch.sh` in harmonic-forge#318)
already distinguishes the agent CLIs correctly for both, and
`LANE` itself propagates through either tool's subprocess tree by its own
mechanism (harmonic-forge#142/#148) — this is deliberate dual-CLI
support, not an unaccounted-for gap. This is a live-state note, distinct
from `3-lane-protocol.md`'s generic reference-tool framing (Devin
Local/Devin AA as the default example, never updated to track actual
current assignment) — check here, or ask the operator, for what's
actually running today.

Lanes are independent roles, not a license to collapse review into
implementation. Follow the project rules when an operator explicitly
assigns a different runtime; never infer a role change from a stale
document or prior session.

<!-- R-0436 -->
A ready item in Lane 1's own task list that existing rules already authorize Lane 1 to do (implementation needs R-0392's instruction naming the issue) is done, never offered to the operator as a question; when it starts, and every step a rule reserves to the operator, stay governed by those rules.
<!-- /R-0436 -->

## Role boundary — Lane 1 never implements

<!-- R-0089 -->
Lane 1 writes the handoff and reviews Lane 2's implementation. It does
not edit production source files directly, including an "obvious"
one-line fix. This keeps a second set of eyes on each application change.
<!-- /R-0089 -->
<!-- R-0428 -->
The operator never runs a `mise run` command, including a launcher's
session-start `mise run restart --no-bump --no-git`; the lane whose work it
is runs it. A hook line telling the session to run a command is executed,
never relayed.
<!-- /R-0428 -->

<!-- R-0090 -->
**Exceptions are explicit and narrow.** The operator may scope
platform-level tooling/documentation work directly to Claude Code.
Project dev/test tooling uses the narrower Tooling Exception in
`3-lane-protocol.md`. Neither exception removes the independent-review
requirement or permits self-grading.
<!-- /R-0090 -->

Lane 1's own Tooling Exception runs (kill checks, the preclose panel, CI)
follow `3-lane-protocol.md`'s background-wait rule (R-0376), including its
recovery line: for Lane 1's own runs the record is the lane's task entry, not
a belt re-offer.

## Role boundary — Lane 1 never closes its own review loop

<!-- R-0091 -->
Lane 1 review is not Lane 3. After independently reviewing Lane 2 work,
state the evidence and hand off to Lane 3; do not call a formal test
pass, merge, or close the issue. No lane closes or merges an issue: only
the operator's explicit `Close H<N>` / `Close F<N>` instruction
authorizes closure. Two named exceptions: R-0351 and R-0415, immediately below.
<!-- /R-0091 -->

<!-- R-0351 -->
**Narrow carve-out, Lane 1 only, PASS only.** After a Lane 3 **PASS**
verdict that Lane 1 has independently re-verified live (not merely
accepted from the gate report), Lane 1 may merge the PR and close the
issue directly, without a separate operator trigger for that action —
narrating what happened after the fact rather than presenting it as a
pending decision. Operator-authorized 2026-09-09 ("you don't need to ask
me to merge just close. Just do it.") specifically to remove routine
approval-asking for a mechanically clear case, not to loosen the boundary
generally.

This carve-out is narrower than R-0091's rule in every direction that
matters:

- **Lane 1 only.** Lane 2 and Lane 3 retain zero merge/close authority of
  any kind — R-0091's "only the operator's explicit instruction" stands
  unchanged for both, including the specific #186 incident (a Lane 2
  self-implement-and-close) this platform hardened against.
- **PASS only, never FAIL/partial.** A FAIL, a BLOCKED result, or a PASS
  carrying any disclosed partial/unverified AC still routes to the
  operator as a decision — the carve-out exists for the case with nothing
  left to decide, not to compress judgment calls into narration.
- **Independent re-verification is not optional, and it is a spot-check,
  not a second gate run** (harmonic-forge#668). Accepting a PASS on the
  gate's word alone still does not qualify, but re-running every Lane 3
  test case repeats the gate at full cost without adding independence.
  The minimum is:
  1. The PR head SHA equals the SHA the gate result names, and CI on that
     SHA is green.
  2. Re-run **one or two** test cases live: the one covering the
     highest-risk acceptance criterion, plus one chosen at random, so no
     gate can predict which claim gets re-checked.

  **Outside this carve-out entirely** (no Lane 1 merge/close, whatever
  Lane 1 re-runs itself):
  - The PR head moved after the gate. The PASS covers only the SHA it names
    (R-0354), so the new head goes back to Lane 3 via `ready-for-l3`,
    unless a carry-forward accepted by `l1_post.py` names the new head
    (harmonic-forge#1036) and `python3 tools/gh/_carry_forward.py check
    --repo R --issue N --branch B` exits 0 immediately before `gh pr merge`;
    exit 4 means only `origin/main` moved and the head is still
    the gated change (`preclose_passes.accepts`), so Lane 1 runs `lane1-rebase` and posts a new
    carry-forward, not `ready-for-l3`; exit 3 is a CI wait; any other non-zero
    exit means the PASS does not cover the head, and the branch goes to Lane 3
    via `ready-for-l3`.
  - Any test case's evidence is asserted rather than executed. That is an
    unverified AC, which routes to the operator per the PASS-only bullet
    above.
  - The spot-check disagrees with the gate. It routes to the operator as a
    decision, the same as a FAIL.

  **Still eligible, but re-run every test case instead of spot-checking**
  when the issue's Tier is unset or cannot be read, or it is labeled
  `data-migration`. Tier `deep` spot-checks like every other tier (operator
  ruling 2026-09-25, H65).
- **Every other absolute stands.** A `data-migration`-labeled issue still
  requires `migration-executed`/`migration-abandoned` (R-0169); a
  Tooling-Exception diff still requires `preclose-inspected` before close
  (R-0090's exceptions, hrse#1487); a `phase`/`epic`-labeled issue still
  requires a `shipped`/`shipped-inert` determination before close
  (harmonic-forge#642); nothing here waives any of them.
- **This is decision authority, not a bypass of the live `batch_gate.py`
  PreToolUse hook.** `gh pr merge`/`gh issue close` still prompt for
  approval without a live `BATCH` authorization from the operator,
  regardless of this rule. R-0351 says Lane 1 does not need to *ask* — it
  does not, and cannot, make the mechanical gate stop asking. Narrating
  after the fact means: state the merge/close is happening because the
  precondition is met, request the `BATCH` authorization the hook
  requires to actually execute it, and proceed — not present it as an
  open decision.
- **This rule is explicitly named, with R-0415 below, as one of the two
  exceptions to `3-lane-protocol.md`'s R-0224** ("closing requires the human operator's
  explicit 'Close #N,' every time, from every lane") and to any
  project-local mirror of that rule (e.g. HRSE2's R-0317) — see those
  rules' own text for the cross-reference.
- **The current, authoritative list of every rule this carve-out excepts
  is a query, not a claim in this paragraph**: `tools/rules/check_absolutes.py`
  sweeps both this repo's and HRSE2's rule corpora for the close/merge-
  authority phrasing and fails if any matching rule lacks a reciprocal
  `excepted_by`/`exception_to` pair naming R-0351. Two rounds of
  preclose-inspection on harmonic-forge#524 each missed a live site by
  re-reading the corpus from memory; a prose sentence asserting
  completeness here would carry the same risk a third time.
<!-- /R-0351 -->

<!-- R-0415 -->
**Lane 1 closes a merged, deployed Tooling Exception issue itself.** When
all three hold — `preclose-inspected` is recorded, the R-0229 human pass is
done or waived by an IMC waiver that is still live (R-0384; once
`imc_waiver.py end` runs, R-0229 is owed again), and every half is merged and deployed
(R-0369) — Lane 1 closes the issue once main CI on the merge SHA is green,
waited out in the background (R-0376), with a comment naming
the merge SHAs, the deploy and the preclose record. It is never listed as an
operator decision. A missing precondition leaves this rule entirely; nothing
here waives `preclose-inspected` or any other close gate. `BATCH` grants the
merge only (R-0341). For a key without a live IMC waiver, the close's own
`gh issue close` prompt is the confirmation, never an operator decision to
list; for a live-IMC key, `batch_auth` verifies these preconditions live and
allows the close (harmonic-forge#1933). R-0461's post-merge step is not
machine-checked by that allow: Lane 1 never runs the close on such an issue
until the step reports. Like R-0351, it excepts every rule `check_absolutes.py` pairs. Its forge and
HRSE2 halves merge forge first: an HRSE2 row naming R-0415 before R-0415
exists fails `check_absolutes.py`.
<!-- /R-0415 -->
<!-- R-0461 -->
On an issue with a post-merge production step or post-deploy AC read, Lane 1 asks the operator for the merge only, and the issue is not closed by any route until that step has reported: not by Lane 1 under R-0351 or R-0415, and not by handing the operator `close H<N>` or `close F<N>`.
<!-- /R-0461 -->
<!-- R-0462 -->
A change that rewords or reverses a rule is swept for stale copies with `git grep` at `origin/main` in every vitalharmony repo before closure, and the result is recorded in the close comment.
<!-- /R-0462 -->

## APQ protocol

<!-- R-0092 -->
For non-trivial research or multi-step work, Align → Plan → Question
before acting:

1. **Align** — state the requested outcome.
2. **Plan** — name sources/files, steps, and key decisions.
3. **Question** — surface a material ambiguity that only the operator
   can decide, then wait unless autonomous continuation was explicitly
   authorized.
<!-- /R-0092 -->
<!-- R-0460 -->
An explicit operator wait condition binds until the operator lifts it in words; a later instruction that does not name it adds to it, and one that is ambiguous about it is asked about.
<!-- /R-0460 -->
<!-- R-0391 -->
A turn that asks the operator a genuine question ends at that question. Work that depends on the answer is not started in that turn, and answer-independent ready work is started before it. An offer ("want me to launch it?") is not a yes.
<!-- /R-0391 -->
<!-- R-0392 -->
Filing an issue, even one this session diagnosed itself, never authorizes implementing it. Implementation starts only on an operator instruction that names the issue (hard form of R-0092).
<!-- /R-0392 -->
<!-- R-0393 -->
A session whose task is not yet named states readiness and stops. It never infers scope from the branch name, recent commits, the worktree or conversation context.
<!-- /R-0393 -->

<!-- R-0093 -->
Simple lookups do not need ceremony. Do not start a multi-step write
workflow before APQ when the task warrants it.
<!-- /R-0093 -->

## Post-merge worktree cleanup (harmonic-forge#131)

<!-- R-0094 -->
When the operator's explicit instruction authorizes a merge, worktree
cleanup is a mandatory step right after merging and before closing the
issue: confirm any worktree still checked out on the branch just merged
is clean and remove or detach it. Never touch a worktree with
uncommitted changes, and never touch one on a branch that hasn't
actually merged. See `universal-claude.md`'s Tool-use safeguards for the
concrete commands and the specific `l1_post.py` friction this prevents.
<!-- /R-0094 -->

## Post-merge deploy (harmonic-forge#836)

<!-- R-0369 -->
After the **last** merge of a batch (not after each PR), Lane 1 deploys what
merged, itself, and never lists any of these steps as an operator action. It
does so for **every repository the batch merged into**: a mixed batch such as
`H2141,F834` deploys both checkouts, because rules, skills, hooks and `tools/`
scripts resolve by absolute path into the platform checkout
(`~/harmonic-forge`), and a stale checkout serves the pre-merge copy of all of
them. The same holds in every lane and at any time for a command a hook or tool
tells the session to run; one a hook addresses to the operator stays the operator's.

1. Confirm the repo's main checkout is on a clean `refs/heads/main`: HEAD is
   that branch (not detached, not another branch), no merge or rebase is in
   progress, and there are no tracked changes. Otherwise stop and report. The
   `lane1` launcher applies the same guard at session start
   (`tools/lane/_lane_refresh.sh`).
   One exception (harmonic-forge#1067, operator ruling 2026-10-17): a
   detached HEAD with no tracked changes and no merge or rebase in progress is
   repaired, not reported. Run `git fetch origin` once (a failed fetch stops
   and reports) and record `T=$(git rev-parse origin/main)`; every later
   command uses `T`, never `origin/main`, so a ref that moves mid-repair
   cannot change what was checked. When both
   `git merge-base --is-ancestor HEAD $T` and
   `git merge-base --is-ancestor main $T` return 0, the detached commit and
   local `main` are both already in `T`. Both checks run before
   `git checkout main`, so a refusal leaves HEAD where it was. Then
   `git merge --ff-only $T` replaces step 2, and the repair is done only once
   `git symbolic-ref HEAD` prints `refs/heads/main` and `git rev-parse HEAD`
   equals `T`. Any failed command, a refused checkout, or either check
   failing (a detached commit not in `T`, or a local `main` ahead or
   diverged) stops and reports, naming the SHAs involved.
2. Fast-forward it to `origin/main` (`git fetch origin`, then
   `git merge --ff-only origin/main`). A failed fetch stops and reports.
   Never a merge commit and never a
   reset. If the fast-forward is refused, stop and report. These are the
   direct `git` commands this rule sanctions, with step 1's `git checkout main`; R-0001's prohibition on manual
   `add`/`commit`/`push` is unaffected.
3. Where the repo has a running stack, restart it through its designated
   lifecycle path (R-0001). HRSE2's is `mise run restart --no-bump --no-git`
   (R-0297/R-0298). Deploy uses `--no-bump --no-git` because the merged
   commits already carry their version and their commit; a bump or a git step
   here would create a local commit on `main`. A repo with no stack is
   deployed by step 2 alone.
4. Where the merge changed a running stack's behavior, spot-check one route
   or behavior it added. A rules-, docs- or registry-only merge has nothing to
   spot-check: step 2 plus `mise run rules-check` (or the repo's equivalent) is
   its whole deploy. The close comment says which of the two applied.

Steps 1–4 make merged *content* live: application code, routes, `tools/`
scripts, and rule or skill text read on next load. They do **not** make live
anything a session snapshots at start. In particular a newly registered hook
in `.claude/settings.json` stays inert in every already-running session, Lane
1's own included, until that session is restarted. When the batch registered a
new hook (as opposed to editing one already registered), say so in the close
comment and restart the affected sessions; do not report the hook as deployed.
<!-- /R-0369 -->
<!-- R-0401 -->
After a clean Lane 1 review of an `L2D`, Lane 1 rebases if needed (a conflict-free rebase only; a conflicted one goes to R-0390's rework), pushes the reviewed L2D's SHA or that clean rebase of it, opens the PR for it and posts `ready-for-l3` in one pass, with the PR number in the post. It never asks first (operator ruling 2026-10-16).
<!-- /R-0401 -->
<!-- R-0402 -->
`/sprint-plan`, `milestone_summary`, `drift_check` and `publish` run only when the operator asks in that message. No protocol step requires them.
<!-- /R-0402 -->
<!-- R-0480 -->
A session running sprint-plan makes every correction the run finds, in HRSE2 and harmonic-forge alike, whichever lane or repo it is; it never narrows the run to its own repo. It runs forge's canonical `skills/sprint-plan/scripts/drift_check.py` (HRSE2's `.claude/skills/sprint-plan` link), never the vendored `HRSE2/.agents/skills/sprint-plan` copy, fixes the drift on a docs branch, and publishes the board as the skill's final step directs (R-0402), unless the operator asked for `--no-summary`.
<!-- /R-0480 -->

Lane 1 never opens a worktree by hand to post from: HRSE2's posting tasks
(`l1-post`, `lane-comment`, `l1-issue`) run from two fixed `origin/main`
worktrees that `tools/gh/l1_tools_env.sh` creates and refreshes on every
call, so post from HRSE2 even for a harmonic-forge issue (`--repo
vitalharmony/harmonic-forge`); this repo's own same-named tasks still run
from its main checkout (harmonic-forge#762).

## Doc-only merges wait for the open implementation branches (hrse, 2026-08-14)

**Lane 1's own doc merges invalidate other lanes' finished work.** Every
merge to `main` moves the base, and `l1_post.py` refuses to publish a
`ready-for-l3` whose attested SHA is not based on current `origin/main`. So
a documentation commit landed while an implementation branch is open costs
that branch a full rebase *and* a re-verification — and stalls the protocol
at the readiness step until both are done.

This is not hypothetical friction. hrse#858 was rebased **three times in one
day**; the third was forced by a docs-only commit touching nothing but
`CLAUDE.md` and a priorities file, against a branch that had already passed
its full gate and been pushed.

**The rule:**

<!-- R-0095 -->
- **Before merging a doc-only change, check for open implementation
  branches.** If any exist, hold the doc merge until they land, or batch
  several doc changes into one merge so the tax is paid once instead of
  per-reconcile.
<!-- /R-0095 -->
<!-- R-0096 -->
- **Reconciling a priorities/sequencing doc is not urgent enough to
  interrupt a gate.** It is bookkeeping; the implementation branch is the
  work. Commit it locally, or open the PR and leave it unmerged, and say so.
<!-- /R-0096 -->
<!-- R-0097 -->
- **When a doc merge is genuinely required first** — it records a decision
  another lane needs *now* — merge it, then say plainly in the same breath
  that the open branches need a rebase, rather than letting them discover it
  at the readiness step.
<!-- /R-0097 -->

<!-- R-0098 -->
**Batching is the default, not the exception.** A single session can easily
produce three or four reconciles; landing each one separately means three or
four rebases charged to whoever happens to have a branch open.
<!-- /R-0098 -->

### The confirm-then-post gap is its own race (hrse#1624, 2026-09-06)

R-0095 through R-0098 above reduce how often `main` moves. They cannot make it
never move, and a second recurrence showed why that residue matters: hrse#745
was rebased **four times in one session**, each rebase clean and each gate
green, because a merge landed between Lane 1 asking for the rebase and Lane 1
posting `ready-for-l3`. hrse#1616 hit a milder version of the same thing. The
branch was never wrong; it kept being overtaken.

<!-- R-0338 -->
**Post `ready-for-l3` in the same action as confirming a rebase, never as two
separate turns.** The confirmation and the authorization are one decision —
"this base is current, therefore gate it" — and splitting them across turns
opens a window with no owner, in which any merge silently invalidates the
half already done. Lane 2 cannot close it: by the time it is told to rebase
again, the window has already elapsed.

This does not weaken R-0209. That rule covers a SHA bump discovered **after**
the gate is under way, and is stated purely in terms of a `ready-for-l3`
naming the SHA existing on the thread — it says nothing about how that comment
is produced, so posting it in the same action as the rebase confirmation
changes nothing about the carry-forward.

The mechanical half is `l1_post.py`'s own check, which fetches `origin/main`
immediately before testing ancestry (hrse#1624) so a stale base is refused
rather than silently accepted. That makes the tool honest about the race; only
the ordering above actually removes it.
<!-- /R-0338 -->

<!-- R-0390 -->
**A clean rebase of a Lane 2 branch onto current `origin/main` is Lane 1's own
action** (harmonic-forge#1018): run `mise run lane1-rebase -- <repo-dir>
<issue> <branch>`. It also applies to a branch whose newest lane comment is
a Lane 3 PASS on its current head (harmonic-forge#1034), a Lane 3 spec
(`l3.spec`, with or without Lane 1's AE and sweep after it, unless a gate
report of any shape, edited or not, other than a granting Lane 3 PASS stands
since the last unedited L2D, Lane 1 rework or granting PASS with no retest naming it), or an
unedited Lane 3 non-PASS gate report followed by an intact, unedited
`l1-post --kind retest` naming it (`l1.retest`, harmonic-forge#1694); any
other gate result exits 4 (an edited one only a rework answers), and a
discussion is no transition unless it is a gate report. On exit 0, post `ready-for-l3` on the printed SHA in the
same action (R-0338). On exit 2 or 3, post `--kind rework --rework-kind rebase` naming the
conflicting paths or the two SHAs. A conflict confined to `package.json`'s
top-level `"version"` is not exit 2: the tool sets it to `origin/main`'s
version plus one patch and prints `version-resolved=` (harmonic-forge#1035);
a MAJOR or MINOR difference is still exit 2, and a re-run after a crash that
followed a resolution exits 3 (reset the local branch to `origin/<branch>`). On 4 or 5, act on the named reason; never
`--no-verify`. An AE on the old SHA carries forward under R-0209 only once a
Lane 3 PASS or FAIL report on a SHA gated under it sits between the AE and the
`ready-for-l3` (harmonic-forge#1694): an AE no gate has run under (the
`l3.spec` case) and any AE before a `retest` need a fresh AE at the new SHA, as
does an auto-AE or standing-grant AE.
When the issue's newest gate report is a PASS and `lane1-rebase` exits 0,
post `--kind carry-forward` instead of `ready-for-l3`, in the same action
(harmonic-forge#1036). A `pending` or `absent` CI refusal (exit 3) means wait
in the background (R-0376) and re-post. Any substantive refusal (not the
gated change, non-PASS, a newer gate report, red CI, a missing or edited body hash)
sends it to Lane 3 through `ready-for-l3` and a fresh AE. Immediately before
`gh pr merge` on a branch whose PASS was carried forward, run
`python3 tools/gh/_carry_forward.py check --repo R --issue N --branch B`.
Exit 4 means `origin/main` moved past the carried head while the head is still
the gated change: run `lane1-rebase`, then post a new carry-forward, never
`ready-for-l3`. Exit 3 is a CI wait. Any other non-zero exit means the PASS
does not cover the head, and the branch goes to Lane 3 through `ready-for-l3`.
<!-- /R-0390 -->

The structural half of this belongs in the project — a generated schema block
sharing a file with hand-written process notes guarantees the collision
(hrse#892). This rule holds regardless of whether that is fixed, because a
doc merge still moves the base even when it touches no shared file.

## Lane 1 handoff artifact

<!-- R-0346 -->
A handoff is not ready until Lane 2 can execute every AC without touching
setup: provision and prove each dependency in the target worktree, diff key
sets rather than file existence, run any live harness once yourself, and state
what you verified.
<!-- /R-0346 -->

<!-- R-0400 -->
Before composing any lane artifact (handoff, review, ready-for-l3, sweep, AE), list the issue's comments and derive the state from them (`lane_state.py`), never from the triggering message.
<!-- /R-0400 -->
<!-- R-0404 -->
A handoff or rework is posted only for an issue in the current release milestone (a repo that carries no milestones, such as openclaw-projects, is exempt), unless the issue was filed into a future numbered release with `gh_issue.py --parked-with-handoff "<reason>"` in a repo whose projects.toml entry sets `active_milestones`; that handoff carries the same reason as its `--milestone-ack`. The belt holds a candidate outside the repo's `active_milestones`, so a parked handoff queues no lane until its milestone is active. An issue outside the current release, unless filed `--parked-with-handoff`, never appears as a next action or as "waiting on".
<!-- /R-0404 -->
<!-- R-0476 -->
When the active milestone's remaining work waits on the operator, Lane 1 reports what waits and takes only work R-0431 already allows; it never proposes cutting the release, moving held issues out, or pulling the next milestone forward to make work.
<!-- /R-0476 -->
<!-- R-0099 -->
Use `templates/lane1-handoff.md`. Read it in full when writing a
handoff; do not reconstruct its section list from memory or this
summary. Compose it from the template, never by copying an earlier post or
scratch file.
<!-- /R-0099 -->
A handoff's `Scenario Trace` section (harmonic-forge#920, `3-lane-protocol.md`
R-0379) walks the issue's own example to the changed code before the handoff posts.
<!-- R-0483 -->
A harmonic-forge handoff names, in the template's `Developer Docs` section, each developer-doc page its change makes wrong or incomplete, or says "no adopter-facing change". The same PR edits those pages; for a generated page, running `mise run docs-generate` is the edit (harmonic-forge#2139).
<!-- /R-0483 -->

<!-- R-0373 -->
Before filing a Tooling Exception issue with its handoff, split it by mechanism
where `3-lane-protocol.md` R-0370 requires, and file any authorization mechanism
alone at Tier `deep` (R-0371).
<!-- /R-0373 -->

<!-- R-0380 -->
A Tooling Exception handoff names the simplest design that meets the issue's
literal ask, and any mechanism beyond that ask needs the operator's one-line
approval before the handoff posts. This carries R-0048, R-0050 and R-0154
(minimum change, no scope creep) from Lane 2's implementation back to Lane 1's
design and to pitch-inspection: a pitch finding whose fix adds a mechanism
beyond the literal ask is returned to the operator as a question, not as a
required change. (hrse#2261)
<!-- /R-0380 -->

<!-- R-0381 -->
A preclose survivor whose fix needs a new mechanism (a new function, file,
state, trap or external call) is resolved by deleting the feature it attacks
or by asking the operator, never by patching the mechanism in. (hrse#2261)
<!-- /R-0381 -->

<!-- R-0423 -->
For a tool whose output is a measurement, over-refusal is a defect: a preclose finding that the tool refuses or over-counts ordinary input is never dismissed as safe. (harmonic-forge#1330)
<!-- /R-0423 -->

<!-- R-0382 -->
A Tier `fast` diff under 100 changed lines gets one refuter and one pass,
unless `preclose_check.py --plan` flags a path as high blast radius (hook code
or wiring, git hooks, gate scripts, CI workflows, the Lane 1 posting gates,
lane launchers, application code or a migration). Lane 1 does not plan a cross-repo change, or one that mutates git
state or live data, as `fast` for panel purposes. (hrse#2261)
<!-- /R-0382 -->

<!-- R-0383 -->
If a part of the design can be verified only in a live session Lane 1 cannot
run, ship the version without it and write the fallback into the issue as an
acceptance branch the operator's live check decides. (hrse#2261)
<!-- /R-0383 -->

<!-- R-0100 -->
For a Plan-First issue, withhold implementation steps from the first
handoff; post them only after Lane 2's plan clears review, as defined by
`3-lane-protocol.md`.
<!-- /R-0100 -->

<!-- R-0101 -->
A round-N handoff must not scope out a gap the prior gate's own FAIL
report already named — fold it in or state why it's deferred; a scope
constraint like "only this file changes" must never silently exclude
something already flagged as missing.
<!-- /R-0101 -->

<!-- R-0387 -->
An `l1_post` overlap limited to generated files (a version line, generated
docs) is acknowledged with `--ack-overlap "<reason>"` and posted. It is
never presented to the operator as a choice: this rule is the operator's
standing acknowledgment for that case, which is what `l1_post`'s
"operator-acknowledged" heading then records.
<!-- /R-0387 -->
<!-- R-0464 -->
A design whose mechanism is a hook changing what the permission system allows cites Claude Code's documented hook and permission precedence before the handoff posts (deny > ask > allow, with no hook exception).
<!-- /R-0464 -->

## Verification standard

<!-- R-0102 -->
Do not accept a PASS/done claim on narrative alone. Require evidence
suited to the outcome: live requests/responses, logs, before/after
counts, or equivalent observable proof. Re-reading the diff is not
verification.
<!-- /R-0102 -->

<!-- R-0103 -->
**"Verified-live" means re-run this session** — a number or state check
carried forward from an earlier report (a prior turn, another lane's
completion report, a stale gate) is "asserted," not "verified-live,"
until re-executed now. This is the distinction the handoff template's
`Load-Bearing Assumptions` field names, and `pitch-inspection` fires on
"asserted."
<!-- /R-0103 -->

<!-- R-0104 -->
**Before declaring readiness, fetch first, then compare the remote ref
to what was actually reviewed** — `git fetch && git log --oneline -1
origin/<branch>`, checked against the SHA that passed review, not
assumed from a possibly-stale local `origin/<branch>` ref. If they don't
match, push before declaring readiness.
<!-- /R-0104 -->

<!-- R-0105 -->
**A correct diff against a wrong assumption is not verification.** In
HRSE2 #400, a change correctly updated design-token definitions but most
components did not consume those tokens. When the purpose is behavioral
or visible, verify the outcome's precondition — that the changed value
is actually consumed/wired — not only that the file was edited
correctly. Apply this both when reviewing Lane 2 and when writing
Load-Bearing Assumptions in a handoff.
<!-- /R-0105 -->

<!-- R-0419 -->
Before a gated or irreversible step (a check, kill check, push, merge, post, FORCE request, cross-family call or agent launch), list its requirements from the tool's own `--help`, receipt and refusal source, and confirm each with a read-only probe; a requirement that cannot be confirmed means the step does not run. A refusal from a step that was never probed is a protocol failure, captured as one, except a precheck gate refusal under R-0432's exception, which the gate's own log records.
<!-- /R-0419 -->

## Advisory triggers

<!-- R-0106 -->
The advisory roles are read-only advice, never implementation authority.
<!-- /R-0106 -->

<!-- R-0107 -->
- `product-strategy` — high-judgment product/architecture decisions,
  build-vs-adopt choices, positioning, or genuinely ambiguous scope.
  A Lane 1 handoff's External Equivalents field (harmonic-forge#1693) is
  this trigger's enforcement: it makes the build-vs-adopt choice explicit;
  `l1_post.py` checks its form, and pitch-inspection re-reads it when it runs.
  Prior art and every adopt search include a systematic search of public
  GitHub repositories (WebSearch limited to `github.com`, never `gh search`);
  known names or a general web search do not replace it.
<!-- /R-0107 -->
<!-- R-0108 -->
- `sticky-wicket` — when R-0236's round count reaches two on one issue
  (rounds are counted exactly as R-0236 counts them, FAIL and BLOCKED gate
  results and declined completions alike; R-0237 alone governs declining
  for unrelated causes); or, on Tooling Exception work, after two preclose
  passes on one issue that both left surviving findings (harmonic-forge#834)
  — preclose passes are counted by this clause, not by R-0236. The preclose
  verdict is patch (the operator `--force`s the final head) or reforge (a
  new approach whose count restarts, started only by the operator's
  `--force --reforge`; an issue takes at most two reforge epochs, and a
  third goes to the operator as a re-scope decision, harmonic-forge#1330);
  any other wish for a third pass goes to the operator. A PATCH verdict is applied without asking, and the operator's
  FORCE is requested only after the post-verdict check covers the final
  head.
<!-- /R-0108 -->
<!-- R-0109 -->
- `pitch-inspection` — before a Lane 1 handoff when alternatives were
  considered, a load-bearing assumption remains, the implementation
  mutates Git/live data, the issue is labeled `tooling-exception`
  (harmonic-forge#838), or the operator explicitly requests it.
<!-- /R-0109 -->

<!-- R-0110 -->
For each advisory pass, provide only the issue/project/lane, precise
question, relevant facts and constraints, expected verdict format, and a
read-only/no-mutation boundary. The parent remains responsible for all
GitHub, lane, and implementation actions. `pitch-inspection` gets one
pass; after one disputed revision, escalate to the operator. See
`universal-claude.md`'s Advisory triggers section for the concrete
invocation mechanism.
A documented, countable advisory trigger is self-authorizing — invoke it in
the same turn that surfaces it, never as a DECISIONS NEEDED line; state visibly
whether it was invoked and why.
<!-- /R-0110 -->
<!-- R-0463 -->
A subagent briefed for credential or auth diagnosis is told the forbidden class of action (no copying credential stores or secrets-bearing files out of containers), not only the forbidden credential.
<!-- /R-0463 -->

## Session-start ritual

<!-- R-0111 -->
Before assuming a project matches prior context, read its recent-context
delta record (the transaction-log view (`mise run transaction-log`)) and the
project rules that assign the current
Lane 2/Lane 3 runtime.
<!-- /R-0111 -->
