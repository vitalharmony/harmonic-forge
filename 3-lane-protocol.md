# 3-Lane Protocol (Agent-Readable)

Condensed operational directives. For philosophy/rationale, see
`harmonic-forge.md`. This file is what agents load — no narrative prose.
<!-- R-0407 -->
Before its first protocol action a lane session reads, in full, every lane: `3-lane-protocol.md`, `rules/universal-agent.md`, `rules/universal-claude.md`; Lane 1 also: `rules/universal-lane1.md`, `rules/testing-gate.md`; Lane 3 also: `rules/testing-gate.md`; a session in the platform repo's main checkout also: `docs/agent-foundation.md`. `CORPUS` in `tools/hooks/compaction_marker.py` is the list. A protocol question is never answered from memory.
<!-- /R-0407 -->

```
[GitHub Issue] → Dev pulls ticket → [Local 3-Lane Loop] → GitHub PR
                                       │
                                 Lane 1: Blueprint — operator-assigned tool
                                 Lane 2: Muscle — operator-assigned tool
                                 Lane 3: Control Gate — operator-assigned tool
```

<!-- R-0141 -->
**Lanes are roles, not fixed tools.** All three lanes are filled by
whichever tool the operator running that session assigns. Devin Local /
Devin AA was this doc's original reference pairing for Lane 2/Lane 3 and
is retained below as a historical example where it clarifies intent —
Devin is retired from active use as of 2026-08 (see harmonic-forge#317's
multi-agent parity epic). Codex is a current live example for either
Lane 2 or Lane 3 per issue (see the operator's own project rules file,
e.g. its `CLAUDE.md`/`AGENTS.md` or `.claude/rules/`, for the exact trigger phrasing); Claude is qualified
for the same role (the Gemini CLI is retired, harmonic-forge#1113). Claude
Code is Lane 1's
reference/default implementation — this platform's own authoring tool —
but is not fixed by name; an operator may assign a different tool to
Lane 1 via that tool's own equivalent mechanism (see § Lane 1 below).
Different collaborators (see Team Topology below) will likely bring their
own tool preferences for these roles — the protocol's actual requirements
(independent-eyes gating, no lane closes/merges on its own [two named
exceptions: R-0351 and R-0415], HITL-gate language, etc.) are tool-agnostic and apply
identically regardless of which specific tool is filling any lane on a
given session.
<!-- /R-0141 -->

## Lane 1 — Blueprint (reference tool: Claude Code)

*Claude Code is the reference implementation this section is written
against — an operator assigning a different tool to Lane 1 follows the
same requirements below, via that tool's own equivalent mechanism where
a Claude-Code-specific file/path is named. See `rules/universal-lane1.md`
(role-general Lane 1 directives) and `rules/universal-claude.md`
(Claude-Code-CLI mechanics) for the deeper directive set this section
summarizes.*

<!-- R-0142 -->
- Reads the GitHub issue (spec, acceptance criteria, labels).
<!-- /R-0142 -->
<!-- R-0143 -->
- Maps required changes against the project's `CLAUDE.md`/`AGENTS.md` and `.claude/rules/`.
<!-- /R-0143 -->
<!-- R-0144 -->
- Cites exact file(s) and line range(s) affected before writing the handoff.
<!-- /R-0144 -->
<!-- R-0145 -->
- Produces a Lane 1 Handoff Artifact (`templates/lane1-handoff.md`).
<!-- /R-0145 -->
<!-- R-0146 -->
- Includes one concrete test case per requirement in the handoff.
<!-- /R-0146 -->
<!-- R-0147 -->
- **For test cases requiring interactive UI verification, front-loads
  concrete selectors/interaction paths already known from reading the
  code** (exact button labels, roles, click sequences) rather than telling
  Lane 3 to "verify X live" with no starting point. Real cost of not doing
  this: a handoff that just said "use Playwright for real verification"
  left Lane 3 to blind-guess selectors through repeated trial and error,
  costing significant time and command failures on #152 — compare to a
  handoff that already named exact button text, which went smoothly on
  #159. This doesn't replace Lane 3's own exploration where genuinely
  needed, it just removes the exploration Lane 1 could have shortcut by
  already having read the component.
<!-- /R-0147 -->
<!-- R-0148 -->
- **Posts the handoff as a comment on the GitHub issue itself** — not just
  in chat. The issue is the permanent record: root cause, prompt, and (once
  Lane 2/3 finish) the diff and Lane 3 gate result all live on the same
  issue. This is deliberate — it's the raw material for any future
  cross-issue pattern analysis (recurring bug classes, handoff-quality vs.
  first-pass-success correlation), not just a courtesy copy.
<!-- /R-0148 -->
<!-- R-0149 -->
- Never guesses at an ambiguous spec — stops and asks the Tech Lead.
<!-- /R-0149 -->
<!-- R-0150 -->
- **A close that leaves work outstanding links a tracker in the same
  action.** If merging an issue's code leaves anything still to happen —
  a migration to run, a manual verification, an operator step, a
  follow-up someone agreed to — the close either does not happen yet, or
  it happens alongside a linked issue for the remainder. **A closing
  comment describing outstanding work is a record, not a tracker.**
  Nothing reads it, nothing surfaces it, and nothing degrades when it is
  ignored.

  Real cost (hrse#849, 2026-08-13): the code fix merged, the issue
  closed, and the closing comment itself said the run was *"still
  outstanding."* All 219 target rows were untouched. It blocked hrse#847
  and hrse#856 for days and was found only because a human happened to
  notice in conversation. The information was present, honest, and
  written down — and no part of the system was looking at it.

<!-- /R-0150 -->
<!-- R-0151 -->
  This is stated as a rule and deliberately **not** enforced by tooling.
  A detector would have to decide from prose whether a comment describes
  outstanding work, and pattern-matching prose authored by the party
  being checked is a failure class this platform has now paid for
  repeatedly (hrse#859 took four review rounds to abandon it; hrse#871
  shipped with a silent 18% miss for the same reason). Where a specific,
  mechanically-detectable class of outstanding work exists, enforce
  *that* class instead of the general case — hrse#859 gates closing a
  `data-migration` issue on a label, and hrse#867/#871 sweep for the same
  invariant after the fact. Extend by adding classes, not by guessing at
  prose.
<!-- /R-0151 -->
<!-- R-0152 -->
- Does not write production code directly (exception: explicit platform/
  tooling assignments — see `rules/universal-lane1.md`).
<!-- /R-0152 -->

## Lane 2 — Muscle (qualified agents: see ADR-007 § 8)

<!-- R-0350 -->
**Lane 2 never pushes.** It stops at a committed branch in its own worktree
and reports that branch's name and SHA in its completion comment; push, PR,
merge and close are all categorically Lane 1's, including for a branch Lane
2 authored itself.

This is enforced, not merely stated:
`tools/hooks/block_lane2_status_claims.py` (harmonic-forge#398, wired at
`PreToolUse:Bash` in `.claude/settings.json` and `.codex/hooks.json`) denies
`git push` and `gh pr create` for any `LANE=2` session, along with the
sanctioned-wrapper forms a session would otherwise reach for — `gh-as
<account> gh pr create …`, `mise (run|r)? commit --push`, `mise (run|r)?
restart --push`, and `git -C <dir> push`.

**This rule previously said the opposite** — *"Lane 2 pushes its own
branches and does not narrate the push"* — which contradicted the hook
above, R-0003 (*"Push to the remote only when the human operator explicitly
asks"*; it now carries R-0401's standing Lane 1 grant), and HRSE2's own `.claude/rules/hrse2-extended/lane-protocol.md`.
A Lane 2 session followed this file, attempted the push, and got the hook's
denial instead (2026-09-08). Three independent statements agreed with each
other and this one did not, so this one was the outlier. Recorded rather
than silently corrected, so the old wording is not restored as a fix.
<!-- /R-0350 -->

*An operator assigning Claude, Codex, or
another tool to Lane 2 follows the same requirements below, with that
tool's own equivalent mechanism where a tool-specific file/path is named.
See the project's own rules file (e.g. HRSE2's
`.claude/rules/hrse2-extended/lane-protocol.md` "Codex role" section) for how a given tool's Lane 2 assignment is actually
triggered and scoped.*

<!-- R-0153 -->
- Given a short trigger (e.g. `Implement H<N>`) rather than pasted content,
  **fetches the issue and Lane 1's handoff comment from GitHub directly**
  (`gh api repos/OWNER/REPO/issues/N/comments --paginate --jq '.[].body'`,
  REST — see harmonic-forge#220) before doing anything else — same
  expectation already placed on Lane 3 for its own independent issue read.
  Do not wait for or require the handoff to be pasted in chat.
<!-- /R-0153 -->
<!-- R-0154 -->
- Executes exactly what the handoff specifies — no scope creep.
<!-- /R-0154 -->
<!-- R-0155 -->
- Stays within the file targets the handoff defines, and this applies to
  tooling too — never invokes a task explicitly scoped to another lane
  (e.g. `gate-checkout`) even to verify its own change; check the
  underlying script instead.
<!-- /R-0155 -->
<!-- R-0156 -->
- **3 fix attempts max on a single root cause; 4th failure stops and
  reports back instead of continuing to iterate.** This cap already
  existed for Lane 3 (see Escalation, below) but was never written for
  Lane 2 — a real gap: Lane 2 is the lane that does most of the iterative
  "try something, test it, try again" work on a genuinely hard bug, and
  had no explicit trigger to stop and ask for help instead of continuing
  to churn. Real incident: #152's focus-trap fix (a live-DOM behavioral
  bug, hard to iterate on blind without a visual feedback loop) took
  substantially more churn than it should have before Lane 2 landed a
  working fix. It got there, but an adversarial check-in after a few
  failed attempts — comparing notes with Lane 1 or escalating to the Tech
  Lead — would likely have converged faster than continuing to iterate
  solo. When reporting completion after multiple attempts, **include what
  was tried and ruled out**, not just the final working diff — that
  history is exactly what Lane 1's review should look at when deciding if
  the fix is sound or got there by luck.
<!-- /R-0156 -->
<!-- R-0157 -->
- **Never executes the write/apply path of a data-modifying script —
  categorically, no exception, regardless of what the handoff says.**
  Lane 2 may write a migration/fix script and verify it via dry-run or
  fixture-only testing, but the actual execution against real data is
  never Lane 2's action — see Lane 3's execution authority below. This
  rule has no "unless explicitly authorized" clause on purpose: an earlier
  version of this rule had one, and it likely contributed to two real,
  confirmed violations in a row (#154 — Lane 2 hardcoded and ran a
  data-correcting script for a specific bad edge that was only ever cited
  as motivating context, not asked for as work; #155 — Lane 2 ran a
  properly-scoped migration's `--apply` flag against full production
  during its own implementation, when only dry-run/fixture verification
  was authorized). Both times, Lane 2 could correctly quote the
  then-current rule verbatim when asked directly — confirming this is not
  a stale-rules problem, it's that a textual prohibition alone doesn't
  reliably hold against the pull of "let me verify this actually works."
  The fix is structural, not another sentence: Lane 2 is never granted
  this capability at all, so there's nothing to correctly or incorrectly
  apply in the moment. Same posture on any other lane's own scope decision
  (e.g. Lane 3's `--execute` pass) — surface a fact, never frame or ask
  about it, and never assert readiness for the next lane.
<!-- /R-0157 -->
<!-- R-0158 -->
- Reads the cited file(s) and quotes the root-cause line before editing.
<!-- /R-0158 -->
<!-- R-0159 -->
- Obeys `rules/universal-agent.md` + language-specific rule files (size
  threshold, no raw LLM/API calls outside the designated gateway, parameterized
  queries).
<!-- /R-0159 -->
<!-- R-0160 -->
- **Posts to the issue on every stop, unprompted** (completion, BLOCKED,
  plan, correction, rebase — chat is not the record), via `l2_post.py`,
  which also closes the raw-transport hole above (harmonic-forge#371).
<!-- /R-0160 -->
<!-- R-0450 -->
Lane 2 wraps a command in `receipt_runner.py` only after running it bare once, from the same cwd, with correct output, because a failing wrapped command writes that issue's `LOCKED.json`, which refuses every Lane 2 post on the issue except `--kind blocked`.
<!-- /R-0450 -->
<!-- R-0406 -->
Lane 2's `--next` names Lane 1's review. Lane 2 never declares work "ready for Lane 3" or "ready for gate", because readiness is Lane 1's call.
<!-- /R-0406 -->
<!-- R-0473 -->
Narrows the global BLUF rule and R-0356 for Lane 2: Lane 2 hands the operator no discretionary instruction (a UI, FORCE, close or trigger line, or a next-actions list); it records on the issue, and Lane 1 composes every operator-facing step. Every ask another rule requires of Lane 2 stands (the SCAN-line request, R-0432's precheck path, R-0444's wait line, R-0409's silent tick).
<!-- /R-0473 -->

## Lane 3 — Control Gate (qualified agents: see ADR-007 § 8 — Codex's Lane 3 cells are *unqualified*, meaning no suite has been run, not that it is unsafe)

<!-- R-0161 -->
*An operator assigning Claude, Codex,
or another tool to Lane 3 must still meet every requirement below
(independent read before gating, no edits/fixes/commits, FAIL-and-report
rather than work around a blocker, no close/merge without explicit
operator instruction), via that tool's own equivalent mechanism where a
tool-specific file/path is named below. **Mechanical enforcement, not
prose alone, is what actually holds** — this project's own history (see
`.claude/skills/lane3-gate/SKILL.md`'s origin) is a hard-tool-restriction
gate built specifically because prose-only Lane 3 rules were violated
under pressure more than once. Any tool assigned to Lane 3 should get an
equivalent hard restriction (a permission/sandbox profile denying
write/edit/commit/push tools for that session) wherever the tool supports
one, not just an instruction file it's trusted to follow — see
harmonic-forge#317's capability-tier work.*
<!-- /R-0161 -->

<!-- R-0162 -->
- **Own skill file, per-project: `{project}/.claude/skills/lane3-gate/SKILL.md`**
  (repo-local — as of 2026-07-10, not yet synced across projects by
  `sync_rules.py`; currently HRSE2-only). This is a hard-wired enforcement
  mechanism for the never-fixes-anything constraint two sections below,
  originally drafted after diagnosing that prose rules alone weren't
  preventing rationalization past them ("I found the fix and it was easy"
  / "the fix is obviously correct"). The skill explicitly names
  `harmonic-forge/3-lane-protocol.md` and `rules/testing-gate.md` as
  authoritative — it is the enforcement layer, not a second source of
  truth, and should be updated to match if the two ever drift. Cites the
  real incidents (`#176`, `#52`) that produced it. If this pattern proves
  out, worth revisiting whether it should be added to `sync_rules.py`'s
  distribution so other projects get the same hard-wired protection, not
  just prose.
<!-- /R-0162 -->
<!-- R-0163 -->
- Runs locally. Reads the GitHub issue independently — **never reads Lane
  2's code, or Lane 2's own implementation-report comment on the issue
  thread, before writing its test spec.** Lane 3 reads only: the issue
  body, Lane 1's original handoff comment, and (if present) a second Lane
  1 comment addressed specifically to Lane 3, written after Lane 2
  finishes, carrying any caveats the HITL gate turned up (real example,
  #153: "the named test-pair's data has since changed, construct a
  fixture instead"). Co-locating every lane's output on one issue is a
  deliberate convenience for Lane 1's own review — it must not become a
  backdoor letting Lane 3 anchor on Lane 2's self-report.
<!-- /R-0163 -->
<!-- R-0164 -->
- Writes a test spec from the issue's acceptance criteria.
<!-- /R-0164 -->
<!-- R-0165 -->
- Submits the test spec for Tech Lead HITL approval
  (`templates/hitl-test-review.md`) before executing anything.
<!-- /R-0165 -->
<!-- R-0166 -->
- After approval, executes tests against Lane 2's implementation. See
  `rules/testing-gate.md` (standard) or `rules/frontend-ui-golden-path.md`
  (UI-only variant) for thresholds.
<!-- /R-0166 -->
<!-- R-0167 -->
- **Interactive tool modes are never used for automated execution.** Any
  browser-automation invocation runs headless with a non-interactive
  reporter (e.g. `--reporter=line`) — never `--debug`, `--ui`, `codegen`,
  or any other mode that opens an inspector/GUI and blocks on human
  interaction. A non-interactive terminal can't surface that prompt, so
  the command hangs until a human notices and cancels it (real failure
  mode, #152). A command needing interactive confirmation is a signal to
  stop and ask, not to keep retrying variants hoping one works headlessly.
<!-- /R-0167 -->
<!-- R-0168 -->
- **Lane 3 is the only lane authorized to execute a data-modifying
  script's write/apply path.** When an issue's scope is itself a data
  migration or correction (not just testing already-written application
  code — e.g. #155's shape), the test spec submitted for HITL approval
  must say so explicitly: the plan includes actually running the
  migration for real, not just verifying it against fixtures. HITL
  approval of that spec is the approval to execute it — reusing the
  pre-execution approval gate Lane 3 already has for every spec, closing
  the #154/#155 gap structurally: nothing runs against real data without
  HITL having approved that specific action first.
<!-- /R-0168 -->
<!-- R-0169 -->
- **A data-migration issue does not close on the code merge — it closes
  when the migration has run, evidenced.** Real incident, hrse#849
  (2026-08-13): the code merged, the issue closed, and the closing
  comment itself said the run was "still outstanding" — all 219 target
  rows untouched, blocking two other issues for days until a human
  noticed in conversation. Merging the code satisfies every check that
  exists, so an unevidenced close looks legitimate. **Mark such an issue
  `data-migration` at filing time**; closing it then requires the
  `migration-executed` label, or `migration-abandoned` with reasoning in
  a comment when the run is deliberately not happening. Enforced by
  `tools/hooks/block_data_migration_close.py` (hrse#859).

<!-- /R-0169 -->
<!-- R-0170 -->
  **The credential is a label, not text in a comment — an expensive
  lesson.** Four review rounds rejected comment-parsing designs; the
  decisive one (hrse#866) showed that once an example marker's exact
  format is published anywhere, *every published example is itself a
  valid credential* — hrse#866's own body carried a fenced example
  receipt naming hrse#849, and pasting that body onto the thread would
  have opened the gate for the exact issue the hook exists to protect.
  Narrowing where an example may legally appear (not blockquoted, not
  fenced, not indented) is a blocklist maintained against your own
  documentation, and it does not converge. A label is not this: applying
  one is a distinct action from naming one, and it carries an actor and
  timestamp in the timeline that pasted text does not. (Two related
  non-solutions, for the same reason: a gate-readiness sweep is a
  **pre**-execution artifact, and a Lane 3 gate report evidences that
  tests ran, not that rows changed — hrse#848 passed 12 of 13 checks with
  the thirteenth knowingly unexecuted.)

<!-- /R-0170 -->
<!-- R-0171 -->
  **The load-bearing control is the after-the-fact sweep, hrse#867
  (shipped 2026-08-14)**: closed `data-migration` issues lacking
  `migration-executed`, folded into the standing hygiene pass — catches
  every close path the `PreToolUse` hook structurally can't see (GraphQL,
  heredoc bodies, the web UI). What it still doesn't close: nothing
  enforces the label is applied *at filing time* — hrse#849 was labelled
  64 minutes after it closed, so neither control would have caught it as
  it actually happened (hrse#871). The hook remains fail-open by design;
  it makes the mistake rare, not impossible.
<!-- /R-0171 -->
<!-- R-0361 -->
- **A `phase`/`epic` closure requires an explicit `shipped`/`shipped-inert`
  determination — neither is the default (harmonic-forge#642).** Scope is
  deliberately narrow: phases and epics only, not every issue, because the
  trigger is closing something OTHER WORK IS SPECIFIED AGAINST — hrse#195
  (BACKLOG-052 Phase 4) closed correct, verified, ten of ten tests
  passing, and produced nothing; `DISCUSSED` measured 0 months later,
  while three downstream phases had assumed it was live. Every actor
  disclosed the zero-data state honestly, four separate times, before
  merge — the protocol simply had no criterion this could fail on.

  Apply the `phase` label at filing time. At closure, exactly one of:
  - **`shipped`** — produces output on real, non-fixture data. Requires a
    comment posted AFTER the `shipped` label containing a fenced block of
    that real output — a test result does not qualify.
  - **`shipped-inert`** — correct and verified but cannot yet produce
    output. Requires a native, OPEN `blocked_by` dependency naming the
    supply issue; closing inert with no open blocker is refused.

  Mechanically enforced by `tools/hooks/block_undetermined_phase_close.py`
  (fail-open, same posture as every sibling close hook — it does not see
  GraphQL mutations, heredoc bodies, or web-UI closes) and backstopped
  after the fact by `tools/gh/repo_hygiene.py`'s `audit_phase_closures`
  sweep, which catches every close path the hook structurally can't.
  Neither control enforces that the `phase`/`epic` label itself was
  applied at filing time — the sweep's `phase_candidates` report is the
  read-only mitigation for that one gap, the same relationship
  `data-migration`'s sweep has to its own filing-time gap (hrse#871).
<!-- /R-0361 -->
<!-- R-0172 -->
- Blocked from committing until 100% of tests pass.
<!-- /R-0172 -->
<!-- R-0173 -->
- **Lane 3 never fixes application code, ever, under any circumstance —
  full stop** — self-introduced, pre-existing, trivial, or blocking test
  execution entirely, it makes no difference. Lane 3's only permitted
  write actions: writing/refactoring its own test specs and scripts, and
  executing an already-HITL-approved data-migration script's write/apply
  path (the one exception above — pre-approved, not an in-the-moment
  fix). Every other case: stop and report to Lane 1, or ask the human
  operator directly for live authorization (the correct pattern — human
  directs it live, Lane 3 never decides on its own). "3 auto-fix attempts
  max" below governs retrying Lane 3's own test-spec problems only (a bad
  fixture, a wrong assertion) — never modifying code under test. **Why
  this is structural, not just a boundary**: Marc: *"we WANT the tests to
  fail if L1/L2 built something wrong... defeats the purpose of the
  protocol"* if Lane 3 silently patches a failure instead. A test that
  gets patched by its own tester the moment it fails can never fail
  meaningfully again — a failing test is the protocol working, not a
  problem for Lane 3 to make go away. (Real incident underlying this
  rule, HRSE2 #176: one of three inline self-fixes during a single gate
  run was live human-authorized and fine; two were not — a real bug
  fixed instead of reported, and a plaintext credential hardcoded into a
  compose file instead of fixing the actual invocation problem.)
<!-- /R-0173 -->
<!-- R-0174 -->
- 3 auto-fix attempts max on a single root cause (test-spec issues only, per
  above); 4th failure escalates to Tech Lead instead of retrying.
<!-- /R-0174 -->
<!-- R-0175 -->
- After tests pass, performs a style/refactor pass per the project's
  own rules files — **report-only, same absolute rule as above**: identifies
  violations, never fixes them itself, even trivial ones.
<!-- /R-0175 -->
<!-- R-0176 -->
- Every pass/fail claim must be backed by live execution (request/response,
  log line, before/after count) — a source-code citation is not evidence.
  **The gate report carries that evidence as an artifact, inline or by
  reference** (`~/Harmonic_Projects/testplan/{issue}/` for anything too
  large to paste), not just prose asserting it happened — see
  `rules/testing-gate.md` rule 4 for the full requirement.
<!-- /R-0176 -->
<!-- R-0177 -->
- **Fast-fail on external blockers.** If a live check is blocked by a
  genuine external dependency — a bug in another open issue this ticket's
  verification requires, a missing precondition, an environment gap that
  isn't this ticket's to fix — Lane 3 confirms the blocker is real with
  minimum evidence (one clean repro, not exploratory workarounds), then
  stops and reports it as a gate finding **immediately** — never routing
  around it, mocking past it, or retrying first. Real incident, HRSE2
  #204: Lane 3 tried several workarounds (including a mocked-browser
  test) before finally surfacing a blocker that had *already been fixed*
  by the time the report was filed — Marc: *"L3 burned 3% of my credits
  trying all kinds of crazy work-arounds instead of admitting it was
  blocked... fast-fail... is doctrine in software development."* Distinct
  from the auto-fix rule above (Lane 3's own test-spec issues) — an
  external blocker in another lane's work is always an immediate
  stop-and-report, never something to route around.
<!-- /R-0177 -->

### Observe-and-report — a gate fixture only a writing lane can create (harmonic-forge#401)

<!-- R-0178 -->
**When a gate requires an artifact only a writing lane can create, Lane 1
creates the artifact and Lane 3 observes it.** The verification role stays
with Lane 3 — it still reaches its own verdict, on evidence it did not
manufacture; only the fixture's creation moves. Distinct from a Tooling
Exception (which collapses the lanes into a single implementer): this
splits one action across two lanes while the gate's independence stays
intact.
<!-- /R-0178 -->

Real incident, hrse#1343: TC4 required proving GitHub's own required-check
behavior — a step reporting `skipped`, not `success` — unverifiable
without a real PR. Lane 3 is absolutely barred from creating one
(`block_lane1_status_claims.py`'s Lane 3 write-scoping denial fired
correctly, before any file was touched). Lane 1 opened
`__gate__/h1343-tc4` and PR #1346; Lane 3 observed the delete test
reporting `skipped` and `verify` reporting green.

<!-- R-0179 -->
**Four conditions, all required** — without them this is Lane 1 doing as
it pleases and calling the result a fixture:
1. `__gate__`-prefixed branches — recognizable as gate residue, matching
   the existing ledgered-fixture convention.
2. Trivial, reversible, never-merged changes — no behavior change in any
   file.
3. Closed and branches deleted afterward, including on failure.
4. Lane 3 records the underlying signal, not merely the downstream
   status — a step skipped for the wrong reason is indistinguishable
   otherwise.
<!-- /R-0179 -->

<!-- R-0180 -->
**The boundary on the boundary: applies only when the artifact is
genuinely unproducible by Lane 3.** A gate that merely finds it easier to
have Lane 1 write something does not qualify — this must not become a
convenient route around the prohibition. A PR qualifies because it is the
only thing GitHub will evaluate a required check against; most gate needs
do not reach this bar.
<!-- /R-0180 -->

## Per-Lane Working Directories — git worktree

### Adding a repo: `mise run forge-onboard`, not this procedure

<!-- R-0340 -->
`projects.toml` in harmonic-forge is the manifest of every onboarded and
projected repo, and `mise run forge-onboard --project <name> --apply` is the
normal way to bring one under this protocol — worktrees, directives,
entrypoints, and the shared-memory check in one idempotent command. Run it
without `--apply` to verify; `mise run hygiene` does that across every entry.
Add a repo by adding a manifest entry and a `rules/lane-shorthand.md` prefix
row, never by performing the steps below by hand (harmonic-forge#498).
<!-- /R-0340 -->

The rest of this section is the *reasoning* behind what that command does, and
what to check when it reports a gap.

<!-- R-0181 -->
Each repo a lane touches has a dedicated `git worktree` per lane
(`<repo>-lane2/`, `<repo>-lane3/`, sibling to the main checkout), sharing
one `.git` (history/objects/remotes) so there's no clone duplication —
just filesystem isolation (hrse#278/#332, real incident 2026-07-19: a
`cymagraph-infra` shared checkout went dirty mid-Lane-3-gate because Lane
2 was implementing a different issue in the same directory at the same
time). **Lane 2 always operates in `<repo>-lane2/`; Lane 3 always in
`<repo>-lane3/`; Lane 1 and the human operator use the main checkout.** A
lane starting work in a repo without its dedicated worktree existing yet
should stop and ask, not fall back to the shared main checkout.
<!-- /R-0181 -->

This isolates the *filesystem*, not concurrent *live infrastructure*
mutation (two lanes can still collide applying to the same live cluster
at the same time) — Lane 3's read-only-except-human-attended-mutations
boundary already covers that risk separately.

<!-- R-0182 -->
**The normal way to start a lane session** (harmonic-forge#142) is one of
the `lane1`/`lane2`/`lane3` launcher scripts (`tools/lane/`, symlinked
onto `$PATH`) rather than a bare `claude`/other-CLI invocation. Each
script, run from anywhere inside a project's worktree tree: derives the
project's base name from the current worktree (`git rev-parse
--show-toplevel`, stripping a trailing `-lane<N>` suffix if present) and
`cd`s into the right sibling directory before launching — `lane1` into
the bare `<project>` checkout, `lane2`/`lane3` into `<project>-lane2`/
`-lane3`, refusing to launch (not falling back to the main checkout) if
that worktree doesn't exist yet; sets the `LANE` environment variable
(see below); wraps the session in a sleep inhibitor (`systemd-inhibit
--what=sleep:idle` where a probe shows it works, else `caffeinate -i`, else
none with one warning; harmonic-forge#1531) so a long batched or unattended
run isn't suspended mid-work; and builds the
launch command per-CLI from the closed agent registry (see below). All three
launchers share one implementation, `tools/lane/_cli_launch.sh` plus
`tools/lane/_agent_registry.sh` and `tools/lane/_lane_args.sh`, sourced the
same way `_gh_config_dir.sh` is — before harmonic-forge#318 the same block
was duplicated inline in each of the three. **`lane3` additionally refuses
to start on unrepaired drift rather than repairing it** (harmonic-forge#322
AC5, below).
<!-- /R-0182 -->
<!-- R-0183 -->
**Proper hygiene is restarting the
session with the right script, never redirecting a running session into
a different lane role mid-conversation** — `LANE` is fixed for a
process's entire lifetime by design (see below), so there is nothing a
running session could do to change it even if asked to.
<!-- /R-0183 -->

#### Per-CLI launch wiring — `laneN --agent`

<!-- R-0184 -->
**`--agent claude|codex` is the canonical interface** (ADR-007 § 3,
implemented in harmonic-forge#322). Native CLI arguments follow, optionally
after a bare `--`:

```bash
lane2 --agent codex                    # start Lane 2 under Codex
lane1 --agent claude -- -p "a prompt"  # native args after --
lane3 --ack-stale "gating PR #123"     # Lane 3 only; see below
```

`tools/lane/_agent_registry.sh` is the **closed registry** and the single
place that knows what each agent needs — a version floor, a per-lane policy
slot, an operator-facing display name, a default flag. An unrecognized
`--agent` value is a hard error that execs nothing.
<!-- /R-0184 -->

| agent | what the launcher injects | why |
|---|---|---|
| `claude` (default) | `--permission-mode auto` (override with `LANE_PERMISSION_MODE`, or pass `--permission-mode` explicitly); `--model opus` at Lane 1 and `--model sonnet` at Lanes 2 and 3 (override with `LANE_DEFAULT_MODEL`, or pass `--model`); `--effort medium` at every lane (override with `LANE_DEFAULT_EFFORT`, or pass `--effort`). Refuses to launch while `CLAUDE_CODE_EFFORT_LEVEL` or `ANTHROPIC_MODEL` is set. `LANE_MODEL` is a tier-hook bypass and is never read here | harmonic-forge#179, #665, #1325 |
| `codex` | `--no-daemon` at every lane, before any subcommand (a top-level flag); a passthrough `--no-daemon` or `--remote` is refused | Codex >= 0.157 otherwise runs tool commands in a shared app-server daemon with no `LANE`, disabling every LANE-keyed guard (harmonic-forge#754). Earlier flag injection broke Codex's argument parsing only because it was placed after the subcommand (harmonic-forge#179) |

<!-- R-0185 -->
`LANE_AGENT` is exported alongside `LANE`, and both are fixed for the
session's lifetime by the same mechanism (see § Lane role signal below —
process-environment inheritance, not `readonly`, which does not survive
`exec`).

**`LANE_CLI` is retained for aliases only** — `claude-api`, `claude-pro` —
and resolves to its agent by prefix against the same closed list. **Passing
both `--agent` and `LANE_CLI` is an error, not a precedence question**
(ADR-007 § 3: an operator who set `LANE_CLI` in a shell profile and then
typed `--agent codex` would otherwise get a session that ignores half of
what they said and reports nothing). A `LANE_CLI` matching no registered
agent is likewise refused rather than execed: before harmonic-forge#322 it
fell through to bare passthrough and silently received no policy injection
and no version floor.
<!-- /R-0185 -->

<!-- R-0186 -->
**Minimum versions** (AC9) are floored at the *minor*, not the patch, except
Claude's, which names a patch: `claude >= 2.1.328`, `codex >= 0.157`, recorded
against the exact patch versions each was qualified at (`2.1.322` / `0.157.0`).
The Codex floor moved from 0.150 to 0.157 in harmonic-forge#754:
the launcher's `--no-daemon` injection is verified only there. A patch-pinned floor would false-alarm on every routine `npm -g`
update while duplicating the parity suite's own version bookkeeping
(harmonic-forge#325); ADR-007 already handles version-specific qualification
there. Claude's patch floor (harmonic-forge#1645) is a safety minimum, not a
qualification: before 2.1.328 a Code Mode script's output could reach
UserPromptSubmit hooks, and the launcher no longer turns Code Mode off. The
launcher compares the patch only when a floor names one.
<!-- /R-0186 -->

<!-- R-0187 -->
#### `lane3` repairs and records — and `lane3-provision`

The gate launcher brings its worktree to `origin/main` and relinks
`backend/.env` at launch (harmonic-forge#761, operator ruling 2026-09-26).
It previously refused instead (harmonic-forge#322 AC5), on the reasoning
that a gate that repairs its own preconditions cannot report on them. That
goal is kept by a different means: **the repair is recorded, never silent.**
`LANE_REFRESH_STATUS`, `_FROM`, `_TO` and `_ENV` are exported into the
session, appended to `~/.local/state/lanes/refresh.log` (one record per
launch, the `backend/.env` status included — a refused launch is recorded
too), and surfaced by the SessionStart launch notice, and the gate report
states whether the worktree was updated. The refuse-and-repair-by-hand design had already
failed twice as a control (lane worktrees found 46 and 63 commits behind).

Both protections survive — neither was dropped:

<!-- /R-0187 -->
<!-- R-0188 -->
| drift | detected how | at launch |
|---|---|---|
| worktree behind `origin/main` (harmonic-forge#255) | `git ls-remote origin refs/heads/main`, never the stale local `origin/main` ref; then a fetch and an ancestry comparison against that SHA | **update and record**; refuse on tracked changes or an undeterminable remote; `--ack-stale "<reason>"` skips the update |
| `backend/.env` not linked to the main checkout's (harmonic-forge#264) | symlink target comparison; never reads the file's contents | **relink and record**, including under `--ack-stale` — **unless** the project declares `lane3_env_task` in `projects.toml` (harmonic-forge#875): then **run that task and record** (`provisioned`) instead, and refuse (`provision-failed`) if the task or the lookup of the declaration fails |

The asymmetry is deliberate. A Lane 3 session gating a deliberately-older
target is not behind by mistake, so staleness has a legitimate form and the
operator states it once, in writing (an empty reason is rejected, following
`l1_post.py`'s `--ack-overlap` precedent). `backend/.env` has no legitimate
per-worktree divergence by default, so it is always relinked — a gate run
against a stale env silently loses its live HTTP/auth test surface
(hrse#792). **One declared exception** (harmonic-forge#875): a project
whose gate worktree legitimately owns its env declares a narrow
`lane3_env_task` in its `[project.protocol]` — hrse's gate worktree holds a
`backend/.env` naming a disposable graph (harmonic-forge#861), which the
relink used to undo. The launcher (and `lane3-provision`) runs that task
with `LANE` unset instead of relinking — resolved from the **main
checkout's** mise config and pointed at the gate worktree with `-- --root
<worktree>`, because the gate worktree's own ref may predate the task
(`--ack-stale`, `skipped-busy`). The task must re-derive the file from the
main checkout on every run, so hrse#792's anti-drift property holds, and
exit non-zero unless the files are verifiably provisioned. The declaration
is read only from the launcher's own forge checkout's `projects.toml`
(`FORGE_PROJECTS_MANIFEST` is not honored there). Only a clean "the project
declares nothing" relinks: a failed or undefined task, or any failure to
look the declaration up (an unreadable `projects.toml`, a checkout matching
no project, an answer that is not one task name), refuses the launch with a
remedy naming which, since reading a failure as "declared nothing" would
relink production credentials back in. And the relink itself only ever
replaces an absent target or a symlink: a real, non-symlink `backend/.env`
in a project declaring nothing is refused (`owned-unexpected`) and left
untouched — never moved aside or replaced — since a real file there is the
#861 shape and means the manifest consulted is wrong.
<!-- /R-0188 -->

<!-- R-0189 -->
**`lane3-provision`** remains the manual form of the same two repairs,
runnable without starting a session:

```bash
lane3-provision   # fetch + check out origin/main, relink backend/.env
```

There is no `--provision` flag on `lane3`: the update is unconditional
unless `--ack-stale`, so no mutate-or-not argument exists to reach an
alias, a shell history, or muscle memory.
<!-- /R-0189 -->

<!-- R-0190 -->
**Retired (harmonic-forge#1113).** This rule governed the Gemini CLI's
launch environment. The Gemini CLI is no longer a lane agent: it cannot
authenticate by OAuth or API key, and `laneN --agent gemini` is refused by
the closed registry.
<!-- /R-0190 -->

<!-- R-0191 -->
**Retired (harmonic-forge#1113).** This rule recorded two Gemini CLI auth
diagnosis traps; the CLI is retired.
<!-- /R-0191 -->

#### The adapter contract — what "supported" means

<!-- R-0192 -->
Which agent may fill which lane is governed by
[`docs/decisions/ADR-007-multi-agent-adapter-contract-and-capability-tiers.md`](docs/decisions/ADR-007-multi-agent-adapter-contract-and-capability-tiers.md),
not by whether the launcher will start it. Three properties from that ADR
are operative here:

1. **The enforcement point is the launcher, not the repo.** An agent
   started outside `laneN` carries no lane enforcement at all — Codex's
   `--sandbox` and Claude's `--settings` both arrive as launch flags. A repo-tracked policy file is reviewable, not active.
2. **Directive prose is never enforcement.** A rule in a directive file
   tells an agent what not to do; a hook or a policy prevents it. The same
   corpus is a hard boundary under Claude Code and nothing at all under an
   agent that never loads the hooks.
3. **Capability tiers are per-capability, not per-agent.** Qualified for
   Lane 3 tier 1 confers nothing about tier 2, and a qualification is
   against a specific CLI version.
<!-- /R-0192 -->

<!-- R-0193 -->
**Retired (harmonic-forge#1113).** Gemini was approved for Lane 1, partially
for Lane 2, and for Lane 3 tier 1 until its elimination as a lane tool on
2026-08-31 (harmonic-forge#496); its CLI, policies and canary were removed in
harmonic-forge#1113. ADR-007 § 7/§ 8 keeps the guard-equivalence record, and
the obligation that matrix carries stands: it is updated in the same change
that adds any new hook.
<!-- /R-0193 -->

#### Gemini Lane 3 — retired

<!-- R-0194 -->
**Retired (harmonic-forge#1113).** The Gemini Lane 3 tier-1 policy is
deleted. Its lesson stands on its own (harmonic-forge#412): an
argument-scoped allowlist on a shell tool is not a boundary.
<!-- /R-0194 -->

<!-- R-0195 -->
**Retired (harmonic-forge#1113).** The `lane3-context` MCP extension that
fed a Gemini Lane 3 session is deleted.
<!-- /R-0195 -->

<!-- R-0196 -->
**Retired in part (harmonic-forge#1113).** The Gemini policy canary is
deleted. The principle stands for any future capability tier: it is qualified
only by a passing run executed by Lane 3, not by the policy's author, and
re-run on every CLI upgrade.
<!-- /R-0196 -->

### Session lifetime — restart at the batch boundary

A session's always-loaded surface — user `CLAUDE.md`, project `CLAUDE.md` and
its imports, unscoped rules, the memory index — measured 88 KB (~22k tokens)
for an HRSE2 Lane 1 session on 2026-09-06. Compaction discards the
conversation, not that preamble, so a heavily-compacted session is one whose
remaining room to think has been repeatedly halved around a fixed cost. Across
all sessions since 2026-09-01 there were 160 compactions.

<!-- R-0339 -->
**Restart a lane session at the batch boundary; never carry one past its
second compaction.** A session's compaction count is shown in the statusline
as `compact:N`, with `!` from the second onward (harmonic-forge#497). The
boundary matters more than the number: restarting mid-issue discards context
the next session must rebuild from the thread, while restarting between issues
costs only what the issue thread already records. `tools/memory/
context_budget.py` reports what a fresh session will pay.
<!-- /R-0339 -->

### Lane role signal — `LANE`

<!-- R-0197 -->
`LANE` is a real OS-level environment variable, set once by the launcher
script at process launch, inherited by that session's entire subprocess
tree — including every `PreToolUse` hook subprocess Claude Code spawns
for that session (verified live, harmonic-forge#142), and, separately,
every hook subprocess Codex spawns for its own sessions via its own
`shell-LANE=3`-style propagation path (verified live, harmonic-forge#148
— Claude Code and Codex each inherit `LANE` into their subprocess trees,
by their own separate mechanisms, not one shared implementation). Project
hooks read it directly (e.g. HRSE2's `scripts/block_lane1_status_claims.py`,
canonicalized at `harmonic-forge/tools/hooks/`, harmonic-forge#149) to
mechanically enforce lane-specific constraints: denying Lane 2 writes
into the main checkout (harmonic-forge#142), denying Lane 3 writes
outside `~/Harmonic_Projects/testplan/` (harmonic-forge#150), gating the
`gate-*` mise tasks (harmonic-forge#151), and gating Codex's own
`scripts/gate_codex_tool.py`'s `mise run gate-*` dispatch on the same
`LANE` signal (harmonic-forge#152, extended by harmonic-forge#190).
<!-- /R-0197 -->

<!-- R-0198 -->
**What `LANE` is not**: not adversarial, not a hard security boundary,
not inferred from conversation text, and not something a session
declares about itself mid-session. It exists specifically because two
earlier designs for the same class of guard both failed real review:

1. A self-declared marker file (a session runs a `*-begin` task to mark
   itself) — filesystem-global with no session-identity check meant one
   session's marker could block an unrelated session's legitimate work,
   and being opt-in meant it never caught the session that skips a
   convention it already knows.
2. A marker armed by pattern-matching the operator's own trigger phrases
   in chat — trigger-shaped text turned out to be unavoidable in normal
   Lane 1 status-relay conversation (proven live: the message that
   triggered a review of this exact design matched its own trigger
   pattern), with no worktree to fall back to for the session it
   falsely armed.

`LANE` set at process launch has neither failure mode: it can't be
mistyped mid-conversation, misread from prose, or left stale by another
session, because it isn't shared state at all — it's a fact about how
one specific process was started, visible only to that process's own
children.
<!-- /R-0198 -->

### Per-Issue Implementation Worktree — distinct from the fixed per-lane worktree above

<!-- R-0199 -->
Lane 2's actual *implementation work for a given issue* happens in a
separate, disposable `~/Harmonic_Projects/.worktrees/<repo>-<issue>-impl` worktree, created fresh
per issue from the fixed `<repo>-lane2/` session worktree above — never
implemented directly in `<repo>-lane2/` itself. Full create/provision/
work/cleanup procedure: see the `impl-worktree` skill.

Two facts the skill doesn't carry, kept here because they're enforcement
and launcher-scope facts, not procedure: **`block_lane1_status_claims.py`'s
Lane 2 denial (a write into the main checkout while `LANE=2`) is the
single live enforcement point for this convention today** — not the
launcher scripts. And **`tools/lane/lane2`/`lane3` have zero scripted
awareness of the per-issue impl worktree** — creating and removing it is
a purely manual, session-driven step.
<!-- /R-0199 -->

## Per-Lane Worktree Reuse Across Issues — Check Before You Checkout

<!-- R-0200 -->
Per-lane isolation (above) is per-*lane*, not per-*issue*: `<repo>-lane3/`
is a single fixed directory reused sequentially across every issue Lane 3
gates. Nothing stops a second actor from checking out a *different*
branch into that same directory while a live process (dev server, running
test) from the first actor's session still has its cwd there — `git
worktree` only blocks checking out the same branch twice, not a different
one (harmonic-forge#137, real incident hrse#439, 2026-07-30: a second
session checked out and rebased a different issue's branch in
`HRSE2-lane3` while Lane 3 was actively gating hrse#439 there, disrupting
the live gate).
<!-- /R-0200 -->

<!-- R-0201 -->
**Before switching branches in a shared per-lane worktree, check for live
processes with cwd inside it.** `gate-checkout` does this automatically
(`tools/worktree/check_worktree_busy.py`, walking `/proc/*/cwd`) and
refuses the checkout if anything other than the caller's own process tree
is running there — always use `mise run gate-checkout <branch>` for this,
never a bare `git checkout`/`git rebase` in a shared lane worktree. If it
refuses: wait, ask the operator, or do prep work (rebase, conflict
resolution) in a disposable scratch worktree (e.g. `~/Harmonic_Projects/.worktrees/<repo>-<issue>-prep`)
instead, only touching the shared lane worktree once it's confirmed idle.
<!-- /R-0201 -->

## Shared Working Directory — Commit Before You Yield

Moved to `universal-agent.md`'s "Shared Working Directory — Commit Before
You Yield" section (harmonic-forge#170) — this is a cross-lane discipline
rule, not protocol-specific, and applies identically to every lane/tool.

## Long waits run in the background

<!-- R-0376 -->
**A step expected to take more than about two minutes runs in the
background**: a CI run, the preclose panel, `kill-check`, a cross-family
call, a full test suite, a pitch-inspection or sticky-wicket agent.

**While it runs, the lane does read-only work on other items.** Reading
threads, reviewing a plan or a completion, drafting a handoff or spec,
preparing a brief, and posting lane comments (a review, handoff, AE and
sweep, `ready-for-l3`, rework) are allowed. Nothing that writes to git in
any checkout is: no commit, push, rebase, branch switch, `gh pr create`,
`gh pr merge` or `mise run restart` on another item. A lane has one
checkout, and it belongs to the waiting task.

**The waiting task resumes as soon as its wait completes**, at the end of
the read-only step in hand, ahead of any other queued item. **A read-only step
whose output is a post is indivisible: it ends when the post lands**, never
with a drafted-but-unposted verdict. A step with no posted output (reading a
thread, preparing a brief) is set down where it stands and picked up again
after the waiting task reaches its own finish line.

| | Claude Code | Codex |
|---|---|---|
| Start in the background | `Monitor` for an external, indeterminate wait (CI, a comment landing); `Bash` with `run_in_background: true` for a bounded local command (R-0086); `Agent` for a subagent | `exec_command` with a short `yield_time_ms` (e.g. 1000); a still-running command returns a `session_id` |
| Learn it finished | The harness re-invokes the session with a notification; do not poll | No notification. Poll with `write_stdin` (`session_id`, `chars: ""`, `yield_time_ms`), which returns new output and, once finished, `exit_code` |
| When to check | On the notification | After each read-only step |
| Parallel agents | `Agent` tool | `collaboration.spawn_agent` (at most four active, including the session); `collaboration.wait_agent` (`timeout_ms`) |

**A Codex lane does not end a turn with an unpolled background session.**
When the read-only work runs out first, it foregrounds the rest of the wait
(polls until `exit_code`) and takes no further item. In a `codex exec` lane
(`tools/lane/lane-queue-run`) the turn is the process, so this keeps the
wait inside the run that started it.

**Recovery after compaction or restart is the lane's own durable record, not
the belt.** Before backgrounding, the lane writes the wait as an open task
entry naming the issue and what is being waited on (the session's task list),
and the entry stays open until the wait is consumed. The belt's
`queued-for-<lane>` re-offer is a second chance over part of this, not the
mechanism: it re-offers every queued item at once to a new lane session, and
an unchanged item within one session only every 4 hours, as a backstop
(harmonic-forge#1007). It fires only where the waiting issue's newest classified comment
is a `QUEUE_KINDS[<lane>]` kind from a `QUEUE_POSTERS[<lane>]` poster. Lane 1's
own Tooling Exception waits have no re-offer at all: `QUEUE_KINDS["l1"]` is
`plan`/`spec`/`gate-result` (a non-PASS, non-BLOCKED one) and
`QUEUE_POSTERS["l1"]` excludes Lane 1's own markers, so
a backgrounded preclose panel, `kill-check` or CI run on an issue whose newest
marker is a PASS or Lane 1's own post is never re-announced. There the task
entry is the only record. This rule adds no shared state.
<!-- /R-0376 -->

### Belt events queue behind the task in hand

<!-- R-0375 -->
**Belt events queue the same way as an unmarked mid-turn message (R-0116), in all three lanes.** A belt event that
arrives while a lane is mid-task (a Monitor line, or work the suspenders loop
discovers) waits behind the current task. The task runs to its finish line,
which is that lane's status post: `L2D`/`L2S`/`L2B` for Lane 2,
`L3S`/`L3P`/`L3F`/`L3B` for Lane 3, and for Lane 1 the post that ends the
task (a handoff, a review, a `ready-for-l3`, an AE and sweep, a rework, or
the close comment). R-0116's three carve-outs apply to operator chat only,
and `NOW` remains the operator's interrupt; a belt event on **another** issue
is not a carve-out. **A belt event on the issue the lane is working right now
is read immediately, before the finish line.** It is not a new item: it amends
the task in hand (for Lane 2, a `rework` changes the spec being implemented;
for Lane 1, a FAIL `gate-result` changes what done means, and never reaches
Lane 2, R-0207), so deferring it finishes the task on
the wrong premise. It is also the one case the belt never re-offers: the
lane's own status post becomes the newest classified comment, so
`queue_cycle` drops the issue and emits `left-queue-for-<lane>`.
R-0116's honesty requirement applies: name the queued event and what it waits
behind, e.g. `"queued-for-l2 H1897 — queued behind H1887, finishing to L2D"`.

**A background wait is not an in-flight step.** Where the current task's only
remaining work is a wait running in the background (R-0376), the lane is not
mid-task for this rule, and R-0376 has precedence for the wait's duration: a
queued belt event may be picked up as read-only work, including its post.
What this rule reserves to the waiting task is the lane's writes (the one
checkout, which R-0376 fences), not its attention. The waiting task resumes
ahead of the picked-up item the moment its wait completes. Handing another
lane work on a second item during a wait is intended.

A deferred `queued-for-<lane>` line on another issue is an open task entry
(as R-0376's recovery is) for the finish line. The belt re-offers it to a new
session at once, else every 4 hours if unchanged, and retracts it
(`left-queue-for-<lane>`) once it clears. That holds for Lane 2/3 inbound,
whose markers Lane 1 posts, and for Lane 1 inbound: plan, spec, a gate
result neither PASS nor BLOCKED, a sticky-wicket trigger, Lane 2's
completion and blocked, and `deferral-trigger`. It does not hold for Lane 1's own waits (R-0376),
nor for a same-issue event. A comment-watch line is emitted once against a
persistent watermark, so a lane handles one carrying owed work as it does
today: for Lane 1, every owed kind its queue does not carry; for Lane 2, the
Plan-First ratification `discussion`.
<!-- /R-0375 -->
<!-- R-0409 -->
A belt or suspenders tick with nothing owed to this lane ends with the final message exactly `·`, after `ScheduleWakeup` on a loop tick. An owed relay is named once, never on every tick.
<!-- /R-0409 -->

<!-- R-0477 -->
A gating CI run queued with 0 jobs for 15+ minutes while GitHub Actions reports operational is stranded: when the operator has authorized re-runs for the issue, or the run blocks an AE the operator already gave, Lane 1 retriggers it in the same tick (close and reopen the PR), or, when an R-0376 wait on another item holds Lane 1, at that task's finish line, and never reports it as still settling.
<!-- /R-0477 -->
<!-- R-0431 -->
On a belt or suspenders tick, a Lane 1 or Lane 2 session whose post waits on another lane or the operator takes the next queued item its own lane owns that does not need the machine (Lane 1: a review, a rebase, a Tooling Exception implementation; Lane 2: a queued handoff or rework); a Lane 3 session takes only its own owed spec or gate, and never fixes application code (R-0173); while a lane's own background wait holds the checkout it does only the read-only work R-0376 allows; it parks on `ScheduleWakeup` only when every item waits on someone else.
<!-- /R-0431 -->
<!-- R-0413 -->
A lane's task list holds one entry per issue it holds until that issue closes. The entry's shape and rules are `tools/hooks/tasklist_hold.py`'s docstring, which the hooks enforce.
<!-- /R-0413 -->
<!-- R-0443 -->
In addition to R-0413: a task-list entry is deleted in the same turn it is completed, whether after `tasklist_hold.py` rule 1's closed rename, under a PARK grant or as its rule 8's future issue, and an entry that is not an issue entry is deleted when its work is done. The list shows open work only. On each loop tick `reconcile_tasklist.py` names a completed entry still on the list, and Stop holds the turn until it is deleted.
<!-- /R-0443 -->

## HITL Gate Language

<!-- R-0202 -->
Lane 2 and Lane 3 sessions (either CLI) post their own results directly to
the GitHub issue thread; Lane 1 (or a session with no `LANE` set) routes
through `mise run l1-post`/`lane-comment` instead (harmonic-forge#190/#191/#193 —
before that fix, Codex Lane 3 always posted directly while Claude Lane 3
was unconditionally blocked, an accidental asymmetry, not a design). This
lets the human
operator (HITL) drive the loop with short, canonical trigger phrases
instead of relaying pasted content between tools. Every trigger names the
issue explicitly (`H<N>`) — multiple issues can be in flight at once, and an
unnumbered trigger is ambiguous. Some triggers go to Lane 1; others go
directly to Lane 2 or Lane 3 in their own respective interfaces, and Lane 1
never sees them or acts on them.
<!-- /R-0202 -->

<!-- R-0330 -->
**`l1-post` and `lane-comment` are not interchangeable — pick by claim kind, not by
which one is unblocked.** Every protocol status claim (`handoff`, `ready-for-l3`,
`sweep`, `ae`, `ae-and-sweep`) goes through `mise run l1-post --kind <kind>`, which
stamps a machine-readable `<!-- l1-post v1; kind=... -->` marker that downstream
tooling (e.g. `harmonic-forge/tools/gh/fetch_lane1_context.py`'s `_LANE1_KINDS`
filter) keys on. `lane-comment` stamps `kind=discussion` and is for ordinary,
non-protocol discussion only. Posting an AE (or any of the other kinds) via
`lane-comment` produces a comment that reads correctly to a human but is invisible
to Lane 3's own spec/AE fetch — it will report the gate blocked with no valid AE
found, even though a plausible-looking one is sitting on the thread (cymagraph-infra#344,
2026-09-02). If `l1-post` itself errors (e.g. it can't resolve `--sha`), the fix is
to run it from a local checkout of the *target* repo at the *target* commit — never
to fall back to `lane-comment` or raw `gh api` as a workaround.
<!-- /R-0330 -->

<!-- R-0203 -->
**The only channel between lanes is a GitHub issue comment, relayed by HITL or an armed belt.**
No lane contacts another lane's live session directly — cross-session
messaging or any HITL-bypassing mechanism, regardless of content or
urgency; seeing another session is fine, addressing it is not. Deny it at
the tool-call level where the repo can — but a hook only protects a
session whose settings wire it (hooks distribute by hand, unlike this
file), so treat this as the standing rule until it does everywhere, not
as a solved problem.
<!-- /R-0203 -->

<!-- R-0204 -->
**Repo-prefixed issue numbers, when more than one repo is in flight.**
Once a collaborator works across multiple repos in the same session, a bare
`#N` is ambiguous the moment both repos happen to have an open issue with
the same number — a real incident, HRSE2 2026-07-18: a status update named
`#26`, and the two repos' issue `#26`s were entirely unrelated work.

**The prefix table is in `rules/lane-shorthand.md`**, which loads in every
session. It is not duplicated here: two copies is how the vocabulary
drifted (harmonic-forge#289). It also carries the parts a list cannot —
that `L` is permanently reserved, that the set is derived from
`isArchived` rather than hand-maintained, and that a cross-account prefix
returning empty means wrong credentials, never absence.
<!-- /R-0204 -->

<!-- R-0205 -->
**Universal, not just for triggers (extended 2026-07-19).** Every issue
reference — a status update, a summary, a plain mention in a comment or
in chat, not only the trigger phrases above — carries its repo's prefix from
the table in `rules/lane-shorthand.md` § Repo prefixes, always, with no
"obviously which repo from context" exception. HITL
often relays an agent's own issue references directly into commands sent
to other lanes; an unprefixed number forces HITL to disambiguate it
first, which defeats the convention's purpose. "Closed #313" is wrong;
"Closed H313" is right, in a summary just as much as in a trigger.
<!-- /R-0205 -->

<!-- R-0206 -->
**Lane-status shorthand.** A quick status update, not a trigger. **The
token table is in `rules/lane-shorthand.md`**, which loads in every session;
it is not duplicated here (harmonic-forge#289). Note `L2P` is **retired** in
favour of `L2S`, and `L2S`/`L3S` are review requests directed at Lane 1
rather than terminal outcomes — a session that reads them as outcomes waits
instead of acting.

A status token is a pointer to go read that lane's actual report on the
issue thread, never a substitute for it — the verification standard above
applies in full.
<!-- /R-0206 -->

<!-- R-0207 -->
**`B` is not a failure verdict, and it is available on every lane** (`L1B`,
`L2B`, `L3B`) — a lane reporting BLOCKED is the protocol working. The
correct response is to fix the blocking condition and re-run, **not** to
route the work back a lane. `L3F` and `L3B` are different outcomes and
conflating them sends the wrong work to the wrong lane:

- **`L3F`** — the gate ran and something failed. The *implementation* is in
  question. Routes to Lane 1, which reviews it and posts the `rework`
  naming what Lane 2 reimplements.

**Lane 2 takes work only from Lane 1 (a handoff, a rework, a Plan-First
ratification). A Lane 3 result of any verdict goes to Lane 1, which decides
what Lane 2 does** (harmonic-forge#1099). This is the canonical statement;
every other copy points here.
- **`L3B`** — the gate could not produce a trustworthy verdict at all. The
  implementation is *not* what is in question; a precondition, the
  environment, or the baseline is. Routes to remediation, then a re-run of
  the same commit.
<!-- /R-0207 -->

Real incident (hrse#847, 2026-08-13): every non-live check passed and the
implementation was sound, but a concurrently-running backend on a stale
worktree had rewritten the live baseline the gate depended on, so Lane 3
could not produce a verdict it could stand behind and reported `L3B`.
Reporting that as `L3F` would have implied the fix was wrong and sent it
back to Lane 2 — the wrong lane, and work that did not need doing. The
environment defect was tracked separately (hrse#863). `L2B` has the same
shape: on hrse#849 Lane 2 twice self-blocked — once on a Plan-First gate
not yet passed, once on being asked to run a data-modifying script it is
categorically not authorized to run — and both refusals were correct.

<!-- R-0208 -->
`AE` (approved, execute) — the operator's go-ahead for Lane 3 to run the
TCs in an already-approved test spec (or Lane 1's, citing the operator's
standing grant, R-0374, or auto-AE, R-0378), distinct from approving the spec's
content (that's the `L3S` → HITL-approval step itself). Like every other
trigger phrase in this section, `AE` must be posted as an actual issue
comment, not only said to Lane 1 in chat — Lane 3 verifies it
independently on the thread before executing any TC, exactly as it
already verifies the gate-readiness sweep. **`AE` and its sweep are one
atomic action, same turn, sweep strictly after** — use the repo's own
atomic wrapper where one exists; otherwise confirm the comment order
before telling HITL either is ready. **The posted AE is Lane 3's trigger.**
After posting, Lane 1 reports the two comment links and says Lane 3 executes;
it does not list a relay to the Lane 3 session as an operator next action, and
does not phrase one as a question (harmonic-forge#824). The next actions it does
list are what the operator still owns: a production AE for a case this AE did
not authorize (unless R-0374 lets Lane 1 post it), a `BATCH`, or a `close`. A Lane 3 session that is not watching
the issue is Lane 3's gap to report, by arming its belt or naming the relay it
needs (`skills/lane3-gate-platform/SKILL.md`), not a step Lane 1 assigns to the
operator. A Claude Code Lane 3 belt prints the posted pair as
`queued-for-l3 kind=sweep owes=gate` (harmonic-forge#851); that event is this
trigger, not a new authority.
<!-- /R-0208 -->
<!-- R-0445 -->
Narrows the global BLUF rule, R-0356's status-report shape and belt rule 8 for Lane 3: a Lane 3 turn omits their next-actions and decisions sections, and puts no discretionary question to the operator (scope, extra checks, what to run next). A turn that posts a status (L3S, L3P, L3F or L3B) ends with that token and the issue link; anything another lane or the operator must act on goes in the posted comment. Every ask another rule requires of Lane 3 (R-0173, R-0181, R-0201, R-0211) stands, as do R-0208's relay line, R-0444's wait line, R-0432's precheck path and R-0409's silent tick.
<!-- /R-0445 -->
<!-- R-0399 -->
Before naming any lane trigger as an operator action, check `git worktree list` and `git branch -a --list "*/<N>-*"` in that issue's repo (anchored, so `<N>` never matches `<N>0` or `x<N>`). If a worktree or branch exists, the trigger was already sent and is not repeated.
<!-- /R-0399 -->
<!-- R-0442 -->
Anything handed to the operator once (a command, a line to type, a lane trigger) is treated as sent: no later turn repeats it in next actions or hedges "if you haven't". When its state matters it is read live (R-0399's check for a trigger, the receipt or the hook's refusal for a grant). Not finding its effect does not unsend it. If no read can settle it, the operator is asked once. It is handed again when it is known not to have landed: a grant expired or was refused, or was consumed by a call that then failed; a tool says to type it again (as R-0421's PARK does); or the operator answers that it was not sent or not received. The new line names which. A change to something already handed goes out as a correction.
<!-- /R-0442 -->

<!-- R-0374 -->
**The operator's standing production AE grant** (harmonic-forge#858; granted
2026-09-26). When a Tier R gate on an issue has passed and the next step is the
production write that gate verified, Lane 1 posts that write step's AE and its
sweep together (R-0208), in the same turn, without asking the operator, only
when all of these hold:

- the AE's **Authorized:** line links the passing Tier R gate-result comment
  and names the SHA it gated ("gated SHA <sha>", the gate-result's `Head-SHA`);
- the commit the write step runs is that SHA, or a later commit whose tree is
  byte-identical to it in every file the gated change touched and every file
  the AE names on an `Apply path:` line, which a later commit must carry (a
  squash merge qualifies, as in R-0354; such an AE posts from the current
  `main` tip without an open PR);
- the AE names the exact production sequence, its stop conditions and the
  expected counts the Tier R gate measured;
- the write step's sweep lists only the cases that Tier R gate verified.

If any of these cannot be shown on the thread, the operator's AE is required:
the grant fails closed. `tools/gh/l1_post.py` checks the first two before a
grant AE posts (a passing, unedited Tier R gate report linked on this issue,
its gated SHA named, and tree identity; `tools/gh/_standing_grant.py`), and refuses
a grant AE carrying `--ack-no-pr-required`, an operator acknowledgment no
operator gave. An AE under this grant never carries forward under R-0209
(`check_lane3_ready` refuses the carry): a new SHA needs a fresh Tier R PASS
before Lane 1 may post another. It
authorizes only the cases the sweep lists, at the tier the sweep declares, and
never uses R-0210's widening. Its **Authorized:** line cites "the operator's
standing AE grant, R-0374", the gate-result comment and the gated SHA, never an
operator message the operator did not send. It excepts R-0208 only as to who
may post the AE; the AE and its sweep stay one atomic action.

The grant reaches only a production write that a passing Tier R gate verified.
It does not reach: a spec whose purpose is a data migration, a step needing the
operator physically present (such as an OAuth consent), any spec approval, or a
write no passing Tier R gate preceded; each keeps the operator's AE. R-0124 and
R-0165 are unchanged. In a grant AE, Lane 1 still surfaces, as information
rather than a question, anything genuinely new: a scope far past the expected
count, possibly non-personal items in a delete, or a data gap that changes what
the write touches.

**That code is a mistake-detector, not an authorization boundary** (operator
decision, 2026-10-02). Every lane posts as the same GitHub account, so no check
on a comment can show who wrote it. The guard catches the honest mistake (an AE
for an ungated SHA, a FAIL or Tier W gate cited, a changed file, an edited
report); it does not stop a session that sets out to forge the evidence. A
grant AE is claimed only on its **Authorized:** line; mentioning this rule
elsewhere claims nothing.

Only the operator can withdraw the grant, and withdrawal takes effect by
removing this rule and its registry row; the operator-memory note is not the
authority once this rule exists.
<!-- /R-0374 -->

<!-- R-0378 -->
**Auto-AE: the operator's `/auto-ae` toggle** (harmonic-forge#874; operator
rulings 2026-10-02 and 2026-10-04). While it is on, Lane 1 stands in for the
operator twice on an issue under a live `BATCH` lease: it approves Lane 3's
spec (excepting R-0124 and R-0165) and posts the AE with its sweep (excepting
R-0208 as to who posts; the pair stays one atomic action). It reaches only a
spec that is Tier R or Tier W throughout. **Never Tier P:** a spec or sweep
without exactly one unfenced `Write tier: R|W` declaration, or with anything
that could mean Tier P anywhere in it (fenced text included), keeps the
operator's AE (and R-0374 for the production step a Tier R gate verified).

- **Only the operator turns it on, only in Lane 1.** The whole prompt must be
  exactly `/auto-ae on`, `/auto-ae off` or `/auto-ae status`, typed into an
  interactive Lane 1 session; `tools/hooks/auto_ae_toggle.py` acts on it at
  `UserPromptSubmit`. The skill of the same name toggles nothing. No agent may
  toggle it: the hook's `PreToolUse` half denies any non-read tool call naming
  its state file and any scheduled prompt (`CronCreate`, `ScheduleWakeup`,
  `RemoteTrigger`) mentioning auto-ae. It is registered wherever Lane 1 runs
  (harmonic-forge and HRSE2).
- **On needs a live `BATCH`**, or the toggle refuses out loud and writes
  nothing. It covers only the leases live when it is turned on, each by its
  key and expiry, and lapses after 12 hours; a later or renewed `BATCH`, even
  for the same issue, needs `/auto-ae on` typed again. Each auto-AE also needs
  that same lease to still be live when it posts. `/auto-ae off` is honored
  from any session, before any other check, and says "STILL ON" if it could
  not remove the state.
- **The AE claims it on its Authorized: line**, citing "auto-AE (R-0378)" and
  the Lane 3 spec comment it approves. `tools/gh/l1_post.py` refuses one
  (`tools/gh/_auto_ae.py`) unless the toggle is on, the issue's lease is live,
  it posts as `ae-and-sweep` at the SHA of the newest `ready-for-l3`, the spec is
  the newest after that `ready-for-l3` (by its footer or by its heading,
  whatever its footer kind) and unedited, the spec and the sweep pass the tier
  rule above, and it carries no `--prod-run` and no `--ack-no-pr-required`.
- **An auto-AE never carries forward** under R-0209 (`check_lane3_ready`
  refuses the carry): a new SHA gets a fresh auto-AE, checked when it posts, or
  the operator's AE.

**The toggle and the post check are a mistake-detector, not a boundary**, as
for R-0374 (operator decision, 2026-10-02). Every lane runs as one user and
posts as one GitHub account. Named residuals: a state-file path composed
indirectly (in `python -c`, or through a shell variable) passes the guard; a
an agent running the hook by hand with a fabricated `/auto-ae on` payload is
not detected (operator ruling, 2026-10-04: forgery, outside a mistake-detector);
and model-written `/auto-ae on` text that the operator
pastes, or that a loop scheduled before the guard existed delivers, toggles it
as if typed. A spec that omits the `Write tier` declaration is never
auto-approved, until Lane 3's spec tool stamps the tier.
<!-- /R-0378 -->

<!-- R-0377 -->
**A Lane 3 production run goes through one root-owned runner, spends one
operator-minted grant, and the AE is its record** (harmonic-forge#878). This is
a guard against an agent running a production step by accident, running the
wrong action, or running one twice. It is **not** a boundary against an agent
determined to misbehave: the lane already runs as the user that holds the
production credential, so the code a grant executes is drift-detected, not
enforced. A Lane 3
case at Tier P in HRSE2 runs only as `/usr/local/libexec/hrse-gate-run --issue
<N> --script scripts/1-<name>.py [--mode apply]` or `... --issue <N>
--count-label <Label>`, never as a hand-composed command naming the main
checkout's `backend/.env`. **The authorization is the grant:** the operator mints
it as root (`sudo /usr/local/libexec/hrse-gate grant <issue> <sha> <action>`)
into `/var/lib/hrse-gate`, a store owned by the `hrse-gate` account, so a lane can
neither create, restore nor read one. One approval (issue and action, never
the agent-controlled SHA) holds at most one live grant, and the runner spends
it atomically before the run, so an interrupted run does not reopen it. Before
spending it, the runner refuses unless `LANE=3`, its root-owned manifest's
digests match the gate script, the migration script's committed blob, the
interpreter binary and the installed broker, and the host's whole `sudo -n -l`
rule set equals the manifest's reviewed set with no password-free `ALL` or
wildcard rule. It runs `sudo` and `git` by absolute path with a scrubbed
`PATH`. **The AE
is the record:** Lane 1 posts it with `l1-post --kind ae[-and-sweep] --prod-run
script=scripts/1-<name>.py[,apply]` (or `count-label=<Label>`) at exactly the
SHA Lane 3 checks out; the declaration lives in the reserved footer, inside the
AE's `body-sha256`, and `check_lane3_ready --require-prod-run` refuses an AE whose
digest is missing or does not match. A sweep's tier never grants a production
run, and a carried-forward `ready-for-l3` (R-0209) never authorizes one. A dry
run and its `--mode apply` are two AEs and two grants; a post-merge step's AE
names the merged `main` SHA, checked out with `gate-checkout`.

The `lane3` launcher passes `--settings` to Claude at Lane 3 only, from the
root-owned `/usr/local/share/hrse-gate/claude-lane3.json`, loaded only when
instance.toml's `lane3_policy` names it (absent, the launch says so and runs
without it; harmonic-forge#1531), and refuses a caller
`--settings` at every Claude lane. That file holds exactly one rule,
`Bash(/usr/local/libexec/hrse-gate-run:*)`, an absolute path to an object the
agent cannot replace. The launcher refuses to launch if the installed file or
its directory is writable by anyone but root, and launches without it if it is
not installed (the classifier then keeps prompting). The rule removes only the
classifier's second block on a run the grant already authorizes; it authorizes
nothing itself. `--mode apply`, not `--apply`, so HRSE2's `ask` rules keep
prompting for every ad hoc `--apply`. Every input an authorization decision
reads is enumerated, with who can write it, in `tools/gate/install-hrse-gate.md`.
Any other production read (an ad hoc `cypher-shell`, a `python -c` with the
main env, a `cat` of the env file) stays guarded only by the classifier, as
before #878, which is the residual that file states. A gate worktree without
the runner installed is reported BLOCKED with that reason, and Lane 3 never
improvises a production read in its place.
<!-- /R-0377 -->
<!-- R-0475 -->
A lane never concludes that a production grant is absent from `hrse-gate status`, which cannot read the grant store as a lane user; the runner's own refusal is the only grant check, and `L3B` for a missing grant is posted only on that refusal.
<!-- /R-0475 -->
<!-- R-0430 -->
A test case that says to relaunch or log in to a lane is reproduced by Lane 1
with the launcher's own flags (e.g. `codex exec` with `_agent_registry.sh`'s
flags, in a disposable worktree). Only an interactive TUI or an OAuth consent
stays the operator's.
<!-- /R-0430 -->

<!-- R-0385 -->
While an R-0377 production AE names `main` at a SHA, Lane 1 merges nothing
into that repo until every production step has reported. A merge moves
`main` and voids both the AE and its grant (incident: H2254, 2026-10-10).
<!-- /R-0385 -->

<!-- R-0209 -->
**A routine retest after a FAIL does not need a new AE/sweep pair.**
HRSE2's `check_lane3_ready.py` (hrse#1102, generalized hrse#1359) already
carries the original AE/sweep's authorization forward onto a new SHA when
Lane 1 posts a `ready-for-l3` naming that SHA after the original
authorizing comment — the `ready-for-l3` alone is sufficient re-authorization
for the fix-and-repush cycle. The carry needs the gate to have run: a Lane 3
PASS or FAIL report on the authority's SHA (or on the SHA of a `ready-for-l3`
that itself carried it) must sit between the authority and that `ready-for-l3`. A BLOCKED report, or none,
does not count, and a Lane 1 `retest` after the authority ends it
(harmonic-forge#1694). Reserve a fresh AE + sweep for when the
*plan* itself changed (a reforged approach, new scope, or a sticky-wicket
reforge) — posting one on every SHA bump regardless is unnecessary
overhead this mechanism already exists to avoid (harmonic-forge#425).
<!-- /R-0209 -->

<!-- R-0210 -->
**An AE may widen what a gate's write tier covers; it may never waive a
lane's absolute role prohibition** (harmonic-forge#401) — those are
different boundaries, and only the first is HITL's to grant through this
trigger. When a gate needs an artifact only a writing lane can produce,
see § Lane 3's observe-and-report pattern above rather than authorizing
the barred lane to produce it directly.
<!-- /R-0210 -->

<!-- R-0211 -->
**Before acting on any trigger, the receiving lane checks the issue's
state.** If `#N` is already closed, stop and ask HITL to confirm the
number before doing anything — don't proceed on the assumption a closed
issue was meant. A typo'd issue number (fat-fingering a digit, or naming
one that was just closed a few messages ago) is an easy, low-cost mistake
to make in a fast-moving session with many issues open at once, and
proceeding against the wrong issue wastes a full lane cycle and produces
a confusing record on the wrong thread. This applies to whichever lane
receives the trigger — Lane 1, Lane 2, or Lane 3 alike.
<!-- /R-0211 -->

<!-- R-0447 -->
A "blocked on #N" or "lands" dependency is met only when #N is closed, read live when implementation starts; #N merged to main with the issue still open does not meet it.
<!-- /R-0447 -->

<!-- R-0212 -->
**Every trigger naming an issue — including a bare "continue"/"proceed" —
means a full, unfiltered re-read first**, body and every comment; a
repeated trigger is often the signal something changed, not evidence it
didn't. Enforce at the trigger phrase itself where the repo can, not by
recall.
The re-read is the body **and** the comments: JDCs and Load-Bearing
Assumptions live in the handoff comment, and the shorthand hook's truncated
preview is not the document.
<!-- /R-0212 -->

Where a step has a typed trigger and a belt event, either one starts it, and
where the lane's belt is armed the event is enough. `H<N>` is the issue key with
its repo's letter (`rules/lane-shorthand.md` § Repo prefixes). An event never
replaces what the operator decides: the AE (unless R-0374 or R-0378 lets Lane 1
post it), the ruling in step 5 and the close in step 6.

<!-- R-0213 -->
1. **Lane 1** diagnoses and posts a handoff comment on the issue (and
   displays it in chat). No trigger needed — this happens unprompted once
   diagnosis is done.
<!-- /R-0213 -->
<!-- R-0214 -->
2. **`Implement H<N>`, or a belt event with `owes=implement`** (→ Lane 2).
   Lane 2 fetches the issue and Lane 1's handoff comment from GitHub itself
   and implements it, posting its own completion report as a comment on the
   issue. **For a plan-first issue (see § Plan-First Implementation), this
   trigger is never sent first — `Plan H<N>` is sent instead** (step 2a
   below); `Implement H<N>` for that issue only follows a PROCEED/PROCEED
   WITH NAMED CHANGES verdict. Real incident this fixes: on HRSE2 #236, the
   handoff's own bolded stop instruction was overridden in practice because
   the literal, most recent go-signal was "implement", which contradicts a
   "but plan first" caveat living in the same comment. Two distinct trigger
   words remove the contradiction instead of relying on Lane 2 resolving it
   correctly every time (see ADR-005).
<!-- /R-0214 -->
<!-- R-0215 -->
   - **2a. `Plan H<N>`, or a belt event with `owes=plan`** (→ Lane 2,
     plan-first issues only). Lane 2 fetches the issue and Lane 1's handoff —
     which for a plan-first issue carries an Implementation Spec section
     explicitly marked withheld rather than an absent one (see § Plan-First
     Implementation; hrse#980 corrected this text, which used to say
     "contains no Implementation Spec section yet" and instructed authors to
     produce artifacts `l1_post.py` rejects) — and posts its implementation
     plan as a comment, then stops. There is nothing to implement from yet,
     so nothing to skip ahead into.
<!-- /R-0215 -->
<!-- R-0216 -->
   - **2b. Lane 2's posted plan (`L2S`), or a belt event with
     `owes=plan-review`** (→ Lane 1, plan-first issues only). Lane 1 invokes
     `pitch-inspection` in plan-review mode and posts the verdict, then
     (if PROCEED/PROCEED WITH NAMED CHANGES) posts the withheld
     Implementation Spec as a follow-up comment — see § Plan-First
     Implementation for the full process. Only after that does Lane 2
     implement: on `Implement H<N>`, or on seeing the posted Implementation
     Spec through its comment watch. The verdict comment alone is not a start
     signal.
<!-- /R-0216 -->
<!-- R-0217 -->
3. **Lane 2's completion (`L2D`), or a belt event with `owes=review`**
   (→ Lane 1). Lane 1 checks the **full working-tree diff** (`git status` / `git diff` across the whole repo,
   not just the files the handoff predicted) against the handoff's
   affected-files list and acceptance criteria — flagging scope creep for
   *anything* touched outside what was specified, including new untracked
   files. Checking only the predicted files is confirmation bias, not
   review, and it has already let a real violation through once (#154 —
   Lane 2 created and ran an unauthorized data-modifying script that a
   predicted-files-only diff never surfaced). Lane 1 also independently
   spot-verifies at least one significant behavioral claim live — never
   just re-reads Lane 2's own description and calls it confirmed. **This
   spot-check stays to fast, deterministic, read-only tools (a curl call,
   a direct DB query, lint/build/mypy, a log grep) — it never runs a
   formal, interactive test suite that was built for Lane 3's own gated
   execution** (e.g. a Playwright suite once one exists). The moment a
   piece of tooling is built as *a lane's designated execution
   capability*, running it from another lane — even just to "spot-check" —
   does that lane's actual job instead of a lightweight check on it. This
   happened for real: Lane 1 ran the full Playwright suite #159 had just
   built (which exists specifically to give Lane 3 real interactive
   verification) as part of a routine completion review, diluting the
   reason Lane 3's independent, HITL-gated execution exists. Same family
   as the Lane 2/Lane 3 data-execution-authority split above — once a
   capability is designated to one lane, another lane doesn't borrow it
   for convenience, no matter how tempting it is when the tooling is new.
<!-- /R-0217 -->
<!-- R-0218 -->
   - **If a problem is found:** Lane 1 posts a correction with
     `l1-post --kind rework --rework-kind correction`, specifying exactly
     what Lane 2 needs to fix, and reports this to HITL instead of
     proceeding. The belt queues it for Lane 2 (`owes=fix`); where no belt
     runs, HITL types `Fix H<N>`, a different word from `Implement H<N>`
     because it signals a correction loop, not new work. Either way it loops
     back to step 2.
<!-- /R-0218 -->
<!-- R-0219 -->
   - **If confirmed clean:** Lane 1 posts a `ready-for-l3` comment addressed
     to Lane 3, carrying any caveats the review turned up, then tells HITL
     it is ready, because a Codex Lane 3 has no belt to see it.
<!-- /R-0219 -->
<!-- R-0220 -->
4. **`Spec H<N>`, or a belt event with `owes=spec`** (→ Lane 3; equivalent,
   harmonic-forge#851). Lane 3 fetches the issue body, Lane 1's original
   handoff comment, and Lane 1's Lane-3-addressed comment from step 3 —
   never Lane 2's comment — via
   `harmonic-forge/tools/gh/fetch_lane1_context.py` (harmonic-forge#254),
   never a manual `gh` read of the full thread, which exposes Lane 2's
   comment before a session can self-censor it (the repeat-violation
   pattern on vitalharmony/hrse#793 this script exists to close
   structurally). Lane 3 derives a test spec from that output and submits
   it for HITL approval (`templates/hitl-test-review.md`) before executing
   anything. After approval, Lane 3 executes and posts its gate report as
   a comment on the issue.
<!-- /R-0220 -->
<!-- R-0449 -->
   A test case, precondition or AC that Lane 1 adds in a `kind=rework` comment is restated in that issue's `ready-for-l3`, because `fetch_lane1_context.py` does not give Lane 3 rework comments.
<!-- /R-0449 -->
<!-- R-0221 -->
5. **Lane 3's gate result: `L3P`, `L3F` or `L3B`** (→ Lane 1). A FAIL also
   arrives as a belt event with `owes=fail-review`; a PASS or BLOCKED arrives
   as a comment-watch line. While a sticky-wicket is owed (R-0236), the event
   is `owes=sticky-wicket` or `owes=sticky-wicket-xf` instead, for a BLOCKED
   too, and that step comes first. Lane 1 reads the issue's Lane 3
   gate comment, confirms every claim is backed by live execution (not
   source-code reasoning) **by inspecting each check's attached evidence
   artifact, not by trusting the prose claim** (see `rules/testing-gate.md`
   rule 4), checks for protocol adherence (Lane 3 avoided
   Lane 2's comment before writing its spec, and did not implement any fix
   itself during its style/refactor pass — see `rules/testing-gate.md`),
   and independently spot-verifies at least one claim live if anything is
   surprising, high-stakes, or contradicts prior known state.
<!-- /R-0221 -->
<!-- R-0222 -->
   - **If a problem is found:** Lane 1 reports the specific issue to HITL
     with a recommendation on where it routes, and HITL decides which. An
     implementation bug goes back to Lane 2 as a `rework` (loop to step 2).
     A gate or spec issue goes back to Lane 3 for a re-test (loop to
     step 4): Lane 1 records it with
     `l1-post --kind retest --gate-result <id>` (harmonic-forge#1694), naming
     the newest Lane 3 gate report (FAIL or BLOCKED). The record queues
     nothing. When the test spec itself must change, Lane 1 then posts the
     correction: in a new `ready-for-l3` (Lane 3's `owes=spec`), or once the
     branch is merged, in a `lane-comment`, and HITL types `Spec H<N>`. A
     fresh AE and sweep are owed before Lane 3 runs again. The record admits a
     `lane1-rebase` and grants no gate authority.
<!-- /R-0222 -->
<!-- R-0223 -->
   - **If confirmed clean:** Lane 1 recommends closing — never a
     unilateral close, **except** the narrow R-0351 carve-out below and
     `universal-lane1.md`'s R-0415 (a merged, deployed Tooling Exception issue).
<!-- /R-0223 -->
<!-- R-0224 -->
6. **HITL says "Close #N"** (→ Lane 1). Lane 1 posts a closing summary
   comment (referencing the gate evidence) and closes the issue. This is
   the only trigger that results in a close, and it is never self-initiated
   — **by any lane**, not just Lane 1, regardless of how clean a prior gate
   or implementation looked. This was originally written naming only Lane 1
   (after HRSE2's `#149` incident); that narrower wording let a real Lane 2
   violation slip through on HRSE2 `#186` — Lane 2 implemented a fix and
   closed the issue itself, with no Lane 3 gate having run at all. The rule
   is: closing requires the human operator's explicit "Close #N," every
   time, from every lane, with no exception for confidence or a clean local
   test pass — **with two named exceptions**: `universal-lane1.md`'s R-0351,
   a narrow, explicitly-scoped Lane-1-only, PASS-only, independently-
   re-verified-only carve-out the operator granted directly (2026-09-09),
   and its R-0415, Lane 1 closing a Tooling Exception issue that is merged,
   deployed and preclose-recorded. Those are the only exceptions this rule
   recognizes; nothing else about "confidence" or "a clean local test pass"
   ever substitutes for HITL's word or either rule's exact preconditions.
<!-- /R-0224 -->

<!-- R-0225 -->
   **A merge-time break routes back to step 2 unless Lane 1 can show —
   not assert — all three:** every gated file hash-verified unchanged, the
   full suite re-run against the known baseline, and any changed assertion
   broken deliberately two ways and restored. Short of that, it isn't
   mechanical.
<!-- /R-0225 -->

## Heavy jobs share the machine (harmonic-forge#1271)

`tools/lane/heavy_slot.py` admits `check`, `check-full`, `e2e-mocked`, kill runs and a
Lane 3 gate from measured load, across all lanes: cores from `load1` against `nproc`,
`MemAvailable`, PSI, and what recently admitted jobs reserved. Waiting is ranked: a
job taken outside the forge's own repo is `high`, a forge job `normal`, first come
within a class, and no `normal` job starts while a `high` one waits (harmonic-forge#1679,
operator D13). It is bounded: past 10 minutes the head starts, memory permitting, once no
job has been admitted in the last 10 minutes. `python3 tools/lane/heavy_slot.py status`
shows holders, queue and readings. A waiting job's line names what it waits on, and a
queued job is working as designed, not stuck. A waiter's place and clock end with its
process, so run these commands in the background, never under a foreground Bash timeout.
It fails open and refuses nothing; harmonic-forge#1272 owns enforcement.

## Tooling Exception — Dev/Test Tooling Skips the Full Loop

The full Lane 1 → Lane 2 → Lane 3 cycle exists to protect code that ships.
Dev/test tooling does not ship, and routing it through the full loop
multiplies every one-line bug into a full gate cycle. Real incident: HRSE2
#233 (parity-test-suite authoring) burned roughly 10 rounds and a full
day's credit budget, with the per-round cost dominated by loop overhead
(a full independent Lane 3 suite re-run per trivial fix), not by the bugs
themselves. Full incident and decision record:
`docs/decisions/ADR-002-tooling-vs-application-3-lane-exception.md`.

<!-- R-0226 -->
**Scope — ALL of the following must hold, or the full loop applies:**
1. The work product is a development/test/verification harness, migration
   script, or repo-local automation — it is never imported by, served by,
   or deployed with application code, and no production or user-facing
   path can execute it.
2. Its blast radius is limited to the dev machine and repo working state,
   and any mutation it performs there is contained by its own design
   (disposable branches, snapshot/restore, scratch dirs outside the
   tracked tree).
3. The operator has explicitly scoped the specific issue as tooling work
   (label `infrastructure` or `tech-debt` plus an explicit note in the
   issue body). This exception never defaults open; when in doubt, it is
   application code. Anything that touches application source, schemas,
   CI that gates merges, secrets handling, or data in the graph is NOT
   tooling work regardless of where the file lives.
<!-- /R-0226 -->

<!-- R-0227 -->
This is the project-level analog of the platform-tooling exception in
`rules/universal-lane1.md` ("The operator may scope platform-level
tooling/documentation work directly to Claude Code."), and carries the
same posture: explicit, per-issue, never assumed.
<!-- /R-0227 -->

<!-- R-0370 -->
**A Tooling Exception issue is split by mechanism at filing** (harmonic-forge#856,
from harmonic-forge#851). File one issue per mechanism when either holds: (i) the
issue is estimated at Tier `deep` (8 points or more), or (ii) at any Tier, two or
more of its mechanisms each touch a high-blast surface as
`tools/gh/preclose_check.py`'s `HIGH_BLAST_PATTERNS` defines it, or `tools/gh/`
(which those patterns do not cover, and where harmonic-forge#851's defect lived).

- **One mechanism** is one design that a single change could remove whole, such
  as one hook, one filter or one rule. It may carry several ACs and several kill
  checks (`tools/gh/kill_check.py` takes one per AC); two kill checks on the same
  design are still one mechanism. Two designs that can be removed independently
  are two mechanisms.
- Dependent children are linked with blocked-by.
- Each child carries its own handoff in the same filing action (R-0039). A child
  whose handoff's file and line citations would be written against code a
  prerequisite that has not landed (a sibling or any other issue) is about to
  change is R-0039's third exception,
  declared with R-0352's deferral shape (trigger, owner, record); that is the
  only reason a child's handoff defers. Any other child whose handoff cannot be
  written is handled exactly as R-0039 handles any issue in that state,
  pipeline-blocking case included; R-0370 adds no case of its own.
- R-0228 removes the relay of that handoff to another lane, not the filing
  artifact itself (R-0228 now says so).
- A single mechanism that is itself deep stays one issue: the rule splits
  bundles, not single mechanisms.
- It applies at filing. An issue already filed is re-split only on the operator's
  word.
- The 13-point decomposition threshold in HRSE2's planning rules (R-0268–R-0274,
  `.claude/skills/lane1-gate/SKILL.md` § Estimation and decomposition) still
  applies to all issues; this rule is narrower and earlier (Tooling Exception
  only, from 8 points). Those rules' three exceptions (research spike,
  production fire, single-line fix) do not carry over here; only the operator's
  override does.

harmonic-forge#851 bundled lane-owned event filtering, Lane 3 auto-pickup and a
per-repo auto-AE toggle in one deep issue. It ran two preclose passes, two
sticky-wicket rulings and a reforge, and the filtering and pickup mechanisms were
re-reviewed at full-panel size every round although the defects sat in the one
authorization path.
<!-- /R-0370 -->

<!-- R-0371 -->
**An authorization mechanism is its own issue and is reviewed at full depth**
(harmonic-forge#856). Any mechanism that mints, relaxes or bypasses an
authorization is filed as its own issue at any Tier, carries board Tier `deep`
whatever its point estimate, and runs `preclose-check` with `--tier deep`.
This Tier overrides the point-to-Tier table in HRSE2's planning rules
(R-0268–R-0274, `.claude/skills/lane1-gate/SKILL.md` § Estimation and
decomposition) for such an issue. That table is a default mapping from points,
and those rules themselves call Tier "a model-routing signal, not a forecast" whose one live
consumer is the model-tier gate, so routing an authorization mechanism to `deep`
at a low point count uses the field as designed. The free-text estimate still
records the actual points, and a lane session on the issue needs the high-tier
model `deep` routes to. Isolating it
must not shrink its review: the panel is 1, 3 or 5 refuters by Tier
(`tools/gh/preclose_check.py`), and `HIGH_BLAST_PATTERNS` flags the
enumerated surfaces below, `tools/runner/`, `tools/gate/` and rule text
(harmonic-forge#1176), so they keep the full panel at any size.

Authorizations, enumerated: an AE or `ready-for-l3`; a `tools/hooks/batch_auth.py`
merge grant; the `preclose-inspected` label gate (R-0233/R-0234); the model-tier
gate (`tools/hooks/model_tier_gate.py`); auto-AE; a waiver of a review
requirement; any relaxation of a `PreToolUse` deny hook. When in doubt, it is its
own issue.
<!-- /R-0371 -->

<!-- R-0228 -->
**Process under the exception:**
- **Single implementer.** One agent (whichever lane the operator assigns,
  including Lane 1/Claude Code as an explicit exception to "Lane 1 never
  implements") designs and writes the tooling in one pass. No Lane 1
  handoff relayed to another lane, no Lane 2 relay, no per-round Lane 3 gates.
  The filing artifact R-0039 requires is still posted with the issue
  (Tooling-Exception eligibility "does not reach this exception").
- **A batch may be delegated to a subagent — its merge and close may
  not.** Running a Tooling Exception batch inside a subagent so the parent
  session stays interruptible is endorsed, not merely tolerated: the
  subagent implements, runs the gate commands, commits, pushes, and opens
  PRs, then stops and reports. `gh pr merge` and `gh issue close` stay
  with the session the operator is in, every time, regardless of how many
  issues the batch covers or how confident the subagent's own report is.
  A subagent that also merges and closes performs the full PR → merge →
  close sequence before the operator ever sees any of it, which is not a
  faster version of R-0229's review below — it is that review not
  happening.
<!-- /R-0228 -->
<!-- R-0229 -->
- **One human-reviewed pass, before the work becomes irreversible** — before
  commit, when the same session implements and closes; before merge/close,
  when a subagent implements a delegated batch per R-0228 above (the
  subagent's own commit and push are not the irreversible step; merge and
  close are). The operator (or a
  designated reviewer who is not the implementer) reviews for exactly
  three things: (1) scope — it is genuinely tooling per the boundary
  above; (2) containment — the mutations it performs on the dev
  machine/repo are bounded and reversible; (3) honesty — its checks
  verify live behavior, not prose claims (`rules/testing-gate.md` still
  applies to what the tooling *asserts*, even though the tooling itself
  skips the gate). **This pass cannot be delegated to the agent that
  implemented the work** — "a designated reviewer who is not the
  implementer" already says so, and a subagent that merges and closes its
  own batch is exactly that violation, not a faster path around it.
  **A delegated batch's completion is verified against live GitHub
  state** (PRs actually opened, comments actually posted on the issue) —
  **never against the subagent's own self-report.** A subagent that
  returns a success narrative having made zero tool calls is
  indistinguishable from one that worked unless something checks the
  world rather than the report; requiring a PR to exist before it can be
  merged makes that failure self-detecting rather than silent.
  One named exception: R-0384 (`rules/lane-tooling-reference.md`, `IMC`).
<!-- /R-0229 -->
<!-- R-0230 -->
- **Even under this exception, the implementer never grades its own
  verification.** If the implementer is Lane 1, a fix Lane 1 just wrote is
  not verified by Lane 1 running it and declaring success — that is the
  same maker-grades-own-work failure the whole 3-lane structure exists to
  prevent, just relocated inside a single lane. Get a second read (a
  fresh-context subagent, or the human reviewer above) before trusting the
  result, especially under time or cost pressure — that is exactly when
  the shortcut is most tempting and least reliable. Real incident, same
  night as #233: Lane 1 wrote a one-line fix, ran it through the suite
  itself without independent review, and had gotten the fix backwards —
  caught only because `sticky-wicket` was invoked afterward. See ADR-002.
  One named exception: R-0384 (`rules/lane-tooling-reference.md`, `IMC`).
<!-- /R-0230 -->
<!-- R-0231 -->
- **Lane 3 still gates the moment the tooling's output matters.** The
  tooling's *first consequential use* — the run whose result approves or
  blocks shipping work — is a Lane 3 gate with the standard evidence
  rules. Lane 3 does not re-gate the tooling itself once it has passed its
  one human-reviewed pass; a defect discovered at that later gate is a
  finding against the tooling, handled under this same exception (fix it,
  one more human-reviewed pass, no return to the full loop).
<!-- /R-0231 -->
<!-- R-0232 -->
- **An issue modifying Lane 3's own gate enforcement is
  Tooling-Exception-eligible by default, stated at filing time** — a
  normal gate run is itself a gate-profile session, so testing new gate
  rules needs the old rules to already permit them: a bootstrap problem,
  not an allow-list patch.
<!-- /R-0232 -->
<!-- R-0233 -->
- **`preclose-inspection` is that second read, and it is now enforced
  rather than remembered (hrse#1487).** Run it on the diff that is about
  to be merged, act on its findings, then record that it ran:

  ```
  gh issue edit <N> --repo <owner/repo> --add-label preclose-inspected
  ```

  `tools/hooks/block_missing_preclose_inspection.py` blocks `gh pr merge`,
  `gh issue close`, and `gh api PATCH … state=closed` on an issue labelled
  `tooling-exception` that does not yet carry `preclose-inspected`.
`preclose-inspection` is required exactly when Lane 1 both implemented and is
closing. Lane 2-implemented work gets Lane 1's own read instead — the hook
fires on the `tooling-exception` label, so an unlabeled self-implemented issue
has no net at all.
<!-- /R-0233 -->

<!-- R-0234 -->
  **It is opt-in, on `tooling-exception`** — like the data-migration close
  gate it is modelled on, and unlike its own first two implementations,
  which gated on the *absence* of a Lane 3 trail and therefore fired on
  every unlabelled issue in both repos. A "not planned" close has no diff
  to inspect, and a gate whose only escape is asserting a review that never
  ran corrodes the signal it depends on. So label the issue
  `tooling-exception` when scoping it under this exception — that label is
  what arms the gate.

  The gate reads **labels, not comment text**: a marker whose format must
  be published is a valid credential wherever it is published, which is why
  naming `preclose-inspected` here — or in the hook's own deny message —
  does not grant it.
<!-- /R-0234 -->

  Real incident, hrse#1476 (2026-09-01): Lane 1 implemented, verified,
  pushed, and went straight to merge/close, skipping the review entirely.
  It only ran because the operator asked afterward, and then found five
  defects, one of which would have shipped the feature inert and green.

<!-- R-0452 -->
A preclose `--complete` whose panel cost was not measured (no panel ran on that head, as on a forced completion, or the runtime reported no usage) records `--cost-unavailable "<reason>"`, never placeholder `--panel-tokens`/`--panel-ms` figures, which every cost report reads as real.
<!-- /R-0452 -->

## Escalation

<!-- R-0235 -->
Any lane escalates to the Tech Lead (human) rather than guessing, looping, or
silently narrowing scope, when:
- The issue spec is ambiguous (Lane 1).
- The handoff itself is unclear or contradicts the project's own rules (`CLAUDE.md`/`AGENTS.md`, `.claude/rules/`) (Lane 2).
- The same root cause survives 3 fix attempts (Lane 3), or a check cannot be
  live-verified in the current environment (Lane 3 — report the gap, don't
  fake the check). **This covers repeated tool/command failures during test
  authoring, not just failed fix-attempts on a specific assertion** — if a
  command fails, hangs, or requires manual intervention 3 times in a row for
  the same underlying reason, that's the same signal as 3 failed fix
  attempts and escalates the same way. Real incident: Lane 3 hit repeated
  bad Playwright command failures while exploring how to interact with the
  app for #152, requiring Marc to manually cancel the terminal multiple
  times, well past the point escalation should have fired.
<!-- /R-0235 -->

### Cross-lane thrashing — the "sticky wicket" circuit breaker

<!-- R-0236 -->
The rules above cap retries *within* one lane's single attempt. A different
failure mode is cross-lane: the same **issue** cycles Lane 2 completion
claim → Lane 3 gate FAIL (or Lane 1 declining a completion claim) round
after round, each round fixing a real, correctly-diagnosed problem, without
the issue converging. Individually each round looks like the protocol
working correctly (Lane 3 catching real bugs, Lane 1 catching real gaps) —
the failure is only visible zoomed out, across rounds.

**Trigger (countable, not a vibe check): 2 consecutive FAIL/declined-
completion verdicts on the same issue.** At that point Lane 1 invokes the
`sticky-wicket` subagent (`agents/sticky-wicket.md`) — fresh context, no
anchoring on the round-by-round history the calling session has
accumulated — to read the full issue thread and diagnose whether the
underlying *approach* is structurally wrong, not just the latest bug. This
is the cross-lane analog of a software circuit breaker: after N failures,
stop retrying the same thing and ask whether the thing itself is broken.
The trigger is mechanical (harmonic-forge#997, #1060): two consecutive non-PASS
rounds make `l1_post.py --kind rework` refuse and the Lane 1 belt emit
`owes=sticky-wicket` until `sticky_receipt.py record` holds the verdict through
the newer round. A round is a Lane 3 gate result (blocked and failed alike) or a
Lane 1 rework (a declined completion); a rework answering the non-PASS gate
result just before it is part of that round. A PASS, or a receipt, resets the
count. One exemption (harmonic-forge#1019):
two BLOCKED results at one Head-SHA, the third-newest not also BLOCKED there, do
not refuse an AE or sweep on that same SHA and do not wake the belt; a rework,
handoff or ready-for-l3 after them still refuses.
**A repeat fire is Astra's to decide (harmonic-forge#1736).** When the receipt
already holds a verdict through an earlier round, the new pair is a repeat: the
belt emits `owes=sticky-wicket-xf`, and only Astra's binding cross-family
verdict or the operator's ruling covers it, never a second same-family verdict.
Lane 1 runs the sticky-wicket agent for its own read, then runs
`sticky_receipt.py record --xf` in the background: it builds the brief, binds
the round with a pending entry, and makes Astra's verify call itself, so the
round's first call is its verdict. Lane 1 posts that verdict and attaches it
with `record --attach`, and only then does it cover the round. The one
decisive assumption's `refuted` is PATCH and `confirmed` is REFORGE; a failed
call or `uncheckable` writes a `refused` entry, and only the operator's
`FORCE <KEY> gate <refusal-id>` line releases `record --operator-ruling`.
<!-- /R-0236 -->

<!-- R-0237 -->
**The unrelated-bug carve-out is category-level, not symptom-level.** Before
Lane 1 declines to invoke `sticky-wicket` because the two verdicts appear to
have different immediate causes, it must classify each finding at the shared
structural level (for example: evidence is not durable across runner lifetime,
credential resolution, or classification logic) and compare those categories.
Different surface symptoms or newly visible failure points do not reset the
counter when both findings belong to one structural category. If the category
matches—or the second round shows escalating effort without that category
shrinking—invoke at verdict two. Decline only when the categories are
genuinely unrelated, and state that distinction explicitly.
<!-- /R-0237 -->

The threshold was lowered from 3 to 2 after HRSE2 #233: by round 3 the
thrashing pattern was already fully visible in hindsight, and every
additional round before the circuit breaker fired cost a full gate cycle.
Two consecutive failed/declined rounds on the same issue is a cheap check
that is either quickly confirmed as "normal iteration — continue" or
catches a structural problem two rounds earlier. (This is a separate
counter from the within-lane retry caps above — a single flaky command
failing twice on an otherwise-converging issue should not trip this; it's
specifically for the same issue producing two full FAIL/declined-completion
verdicts in a row.)

Real incident this rule generalizes from: HRSE2 #233 (parity-test-suite
authoring) cycled roughly 10 rounds of FAIL/declined-completion before the
pattern was named — most rounds' findings were real and correctly caught,
but the reviewing session kept re-diagnosing symptoms (a stray git branch,
a lost stash, an unresolved skip) without stepping back to ask whether the
disposable-branch test architecture itself was the source of the recurring
class of bug. The eventual `sticky-wicket` pass also caught a second-order
instance of the same failure: Lane 1's own self-verification of a fix it
had just written (skipping the subagent and grading its own work) turned
out to be wrong, reverting a correct earlier fix — see
`docs/decisions/ADR-002-tooling-vs-application-3-lane-exception.md` for the
full incident and the process change it produced.

See `agents/sticky-wicket.md` for the subagent's full operating rules.

## Pre-Flight Second Read — Catching a Bad Design Before Lane 2 Starts

`sticky-wicket` (above) is reactive: it fires after thrashing has already
happened. This is its proactive counterpart, for the same underlying
failure mode observed twice in one night during the #233 incident — the
maker (Lane 1) grading its own design, not just its own code. See
`docs/decisions/ADR-003-pitch-inspection-preflight-second-read.md` for the
evaluation that produced this (including the case against a broader
version, which was rejected).

<!-- R-0238 -->
**Trigger — self-declared by Lane 1's own handoff, not a separate risk
assessment.** `templates/lane1-handoff.md` carries two mandatory fields:
*Design Alternatives Considered* and *Load-Bearing Assumptions*. Lane 1
invokes the `pitch-inspection` subagent (`agents/pitch-inspection.md`)
before posting the handoff, whenever any of:
1. Design Alternatives Considered is anything other than "none."
2. Load-Bearing Assumptions contains any entry marked "asserted" rather
   than "verified-live."
3. The implementation's own operation mutates git state or live data
   (beyond the deliverable's normal function).
4. The issue carries the `tooling-exception` label, whatever the other
   three fields say (harmonic-forge#838). A Tooling Exception issue has no
   Lane 3, and its preclose pass runs after the defects are built in: 9 of
   the 12 distinct defects in #834's and #836's preclose passes traced to
   the handoff. `l1_post.py --kind handoff` refuses such a handoff until
   `tools/gh/pitch_receipt.py record` has stored the verdict for that
   issue.
5. The External Equivalents field is form 1 with no `adopt` verdict
   (harmonic-forge#1693).
6. The External Equivalents field claims `Not a build:` while an Affected
   Files row adds a file (harmonic-forge#1718); `l1_post.py` refuses the
   handoff until a verdict is recorded.
<!-- /R-0238 -->

Pitch-inspection check 7 is the open-grammar recognizer check: a design that
parses foreign shell/CLI/config/prose syntax must name the authoritative
signal considered and why it is unavailable (harmonic-forge#845).

Most handoffs — a single obvious design, no unverified assumptions, no
self-mutating automation — post with zero additional review. The two
template fields cost nothing to fill in as "none"; the second read fires
when Lane 1 itself has flagged something contestable, and on every Tooling
Exception handoff (trigger 4).

<!-- R-0239 -->
**One pass, no loop.** `pitch-inspection` returns PROCEED / PROCEED WITH
NAMED CHANGES / REFORGE BEFORE HANDOFF. Lane 1 revises once if needed and
posts. If Lane 1 disagrees with the verdict after that one revision, that
is an escalation to the human operator — never a second pre-flight round.
Building a new thrash source one stage earlier would defeat the point.
<!-- /R-0239 -->

**What this does not cover:** verification-honesty failures (a lane
reporting completion that doesn't match reality) are not a design problem;
no pre-flight review touches that class. It is governed separately by the
verify-live-not-source standard.

## Pre-Handoff Precondition Trace — Stop Reactive Blocker Discovery

Real incident, harmonic-forge#93: a single command hit five consecutive
blockers across five round-trips, each one statically discoverable in the
target's own guard-clause chain before anything was sent. The trace-and-
verify pass was voluntary and memory-triggered, so it only happened once
demanded explicitly. This makes it structural instead.

<!-- R-0240 -->
**Trigger:** the handoff's receiving action is a live/`--apply`/data-
mutating command, or the deliverable's actual location differs from the
issue's tracking repo. Satisfied by `templates/lane1-handoff.md`'s
*Pre-Flight Preconditions* field — every item traced (guard-clause/flag
chain read, evidence pasted inline), verified-present (checked live in the
*receiving* environment), or external-blocked (a genuine unknown needing a
human, e.g. a live-console-only value — name it, don't force-verify it).
A blank/incomplete field on a qualifying handoff is a `pitch-inspection`
trigger, same bar as an "asserted" Load-Bearing Assumption.
<!-- /R-0240 -->

<!-- R-0241 -->
**Symmetric on Lane 2's side.** Lane 2 does not trust Lane 1's field on
faith, the same way Lane 3 never trusts Lane 2's completion claims — it
re-verifies each precondition itself before writing any code, and reports
back a discrepancy rather than proceeding past one. Lane 1 traces wrong
sometimes too (see #93's own incident record).
<!-- /R-0241 -->

**What this does not cover:** genuinely unknowable externals (an OAuth
console value, a third party's live state) stay external-blocked, routed
to the human — this section forces tracing what's knowable, not
verifying the unverifiable.

## Long-Running Script Handoffs — Design for Bounded Verification Up Front

Real incident, HRSE2 #456: a one-time backfill made 251 sequential network
calls and wrote its evidence artifact only when the entire process ended.
Lane 3's execution lifetime was shorter than the run, producing three
consecutive FAIL rounds. Observability patches made the timeout more visible
without changing the untestable all-or-nothing execution shape.

<!-- R-0242 -->
**Trigger:** a handoff specifies a script that will make more than 50
sequential network calls, or Lane 1 otherwise expects one full run may outlive
a single Lane 3 execution turn. Before Lane 2 writes any code, the handoff's
Implementation Spec must require all three:

1. **Incremental checkpointing and resume:** persist progress after bounded
   units of work, with enough identity/state to resume safely without
   repeating completed mutations. Evidence cannot exist only as a terminal
   side effect of a fully completed run.
2. **A bounded-work control:** expose a deterministic limit such as
   `--limit N` so Lane 2 and Lane 3 can execute a representative slice within
   one turn and prove checkpoint/resume behavior.
3. **A network-free report mode:** read checkpoints/results locally and emit
   completion, remaining-work, and error evidence without making network
   calls or resuming the job.

Lane 1 includes a concrete test case for each capability. A qualifying
handoff that omits any of them is incomplete and must not be posted for
implementation. These requirements define a verifiable job shape; adding
progress logs, longer timeouts, or a terminal-only report does not satisfy
them.
<!-- /R-0242 -->

## Live-Verification Specs for Pre-Existing Services — Cite a Duration Budget, Scope the Check

Real incident, HRSE2 #455: a pure structural refactor (no behavior change) required a Lane 3 test case that invoked a pre-existing production service (`run_background_sync`) live and compared before/after results. That service takes 78-98 seconds in real production runs (visible in the service's own logs the whole time) -- three times longer than a Lane 3 execution turn, every time. Three consecutive FAIL rounds chased a capture-mechanism problem (stdout buffering, then a file-write timeout) before recognizing the operation itself could never finish inside the verification window. A companion problem: the same test case demanded value-equality between two live runs against live external data (Gmail/Calendar), which is unfalsifiable on its own since real values legitimately differ run to run.

This differs from "Long-Running Script Handoffs" above: that section governs new scripts Lane 2 is about to write, where Lane 1 can require checkpoint/resume/bounded-work up front. Here the long-running thing is pre-existing code that cannot be redesigned by the issue under test.

<!-- R-0243 -->
**Before approving any Lane 3 test case requiring live invocation of a pre-existing service, Lane 1 must:**

1. **Cite a measured duration budget.** Check the service's own logs or prior run history for its actual wall-clock duration -- do not guess or assume it will finish inside a Lane 3 turn.
2. **If that duration exceeds a Lane 3 turn, scope the check to a bounded subset** -- a single entity, a single integration/branch of the service, or a direct call to an internal sub-function -- rather than a full, unbounded invocation.
3. **Assert return shape, not value-equality, whenever the subject depends on live external data.** Two runs against a live third-party dataset will legitimately differ; require key-set/structure comparison instead.
4. **Route any genuinely unbounded full-service run to the operator or a detached background job as a non-blocking deferred check.** It must never gate a PR inside a single Lane 3 turn.
<!-- /R-0243 -->

## Plan-First Implementation — Reviewing Lane 2's Plan Before Credits Burn

`pitch-inspection` (above) reviews Lane 1's *design* before handoff. But
some handoffs deliberately delegate a design decision to Lane 2 — and Lane
2's resolution of that decision is new, unreviewed design content that
otherwise gets its first review only after implementation credits are
spent. Real incident, HRSE2 #233: a solo Lane 1 read of Lane 2's
unprompted plan caught two real gaps but still approved a design that
went on to generate the issue's recurring bug class across ~10 rounds —
the pause was right, the review was too shallow. This section makes the
pause required for a narrow, self-declared class and routes the review
through fresh context instead of a Lane 1 solo read. Full evaluation,
including the honest cost/benefit case against building this at all:
`docs/decisions/ADR-004-plan-first-implementation-and-comment-formatting.md`.

**Second real incident, ADR-005:** on HRSE2 #236, a handoff carried an
explicit, bolded operator-override instruction to plan-first — restated
three times in the same comment — and Lane 2 still implemented straight to
`main` before any plan was posted. `sticky-wicket`'s live diagnosis: this
was not a wording failure (the instruction was already maximally explicit)
but a co-delivery failure — the same comment that said "stop before
writing code" also contained a complete, numbered Implementation Spec,
i.e. everything needed to skip the gate was handed over *with* the gate.
Two structural fixes below (handoff-splitting, distinct relay triggers)
close that gap; see the ADR for the full incident record and the
rejected alternatives (a stronger single-comment wording, a git-hook-only
fix considered but not sufficient alone since it stops the *commit*, not
the premature write-then-discard cycle a hook can't distinguish from
legitimate iteration).

<!-- R-0244 -->
**Trigger — self-declared by the handoff, not a size judgment.**
`templates/lane1-handoff.md` carries a mandatory field, *Delegated
Judgment Calls* (design decisions Lane 1 explicitly leaves to Lane 2;
"none" is the common, zero-cost answer — most handoffs are unaffected).
Plan-first is required when any of:
1. Delegated Judgment Calls is anything other than "none."
2. The implementation's own operation mutates git state or live data (same
   condition as `pitch-inspection` trigger 3), whether or not the issue is
   under the Tooling Exception.
3. HITL explicitly says `Plan-first H<N>`.
<!-- /R-0244 -->

<!-- R-0379 -->
**Every Lane 1 handoff carries a `Scenario Trace`** (harmonic-forge#920): the
issue's own example (screen, command, input) walked step by step from the
user-visible entry to the exact code the handoff changes, each hop a `file:line`
marked `verified-live` with how it was verified; a command the handoff tells a lane
to run appears with its actual output from a run by Lane 1. `l1_post.py` refuses a
handoff whose trace is absent, a placeholder, without a `file:line`, or without
`verified-live`; whether the trace reaches the changed code is
`agents/pitch-inspection.md` check 8's. Six reworks in LeasePAL's and ke'nekted's
first week traced to handoffs that passed every heading check without walking the
example.
<!-- /R-0379 -->

<!-- R-0245 -->
**Handoff-splitting — the gate is now physical, not voluntary.** For a
plan-first issue, Lane 1's handoff comment **omits the Implementation Spec
section entirely** — design content, affected-files table, root cause,
design alternatives, load-bearing assumptions, delegated judgment calls,
and test cases are all still posted, but the numbered step-by-step
instructions are withheld. There is nothing for Lane 2 to implement from
until the plan review passes, so "implement anyway" is no longer a
self-restraint failure — the spec simply isn't there yet.
<!-- /R-0245 -->

<!-- R-0246 -->
**Process — one extra relay, never a full round-trip:**
- On `Plan H<N>` or `owes=plan` (see § HITL Gate Language step 2a), Lane 2
  posts its implementation plan as a comment on the issue — covering, at
  minimum, its resolution of each delegated judgment call and the
  failure/cleanup paths of any git- or data-mutating mechanics — and
  **stops.** The plan is a natural prefix of work Lane 2 was doing anyway
  (it has already fetched the issue and read the cited files); the
  marginal cost is one comment.
<!-- /R-0246 -->
<!-- R-0247 -->
- Lane 2's posted plan (`L2S`, or `owes=plan-review`) is the trigger for
  Lane 1 (§ HITL Gate Language step 2b). Lane 1 invokes `pitch-inspection`
  in **plan-review mode** (see `agents/pitch-inspection.md`), passing the
  original handoff plus Lane 2's plan; the review covers only the delta
  Lane 2 introduced, not a re-review of the whole handoff. Lane 1 posts the
  verdict as a single comment on the issue. This is a Claude-side subagent call —
  no gate cycle needed.
<!-- /R-0247 -->
<!-- R-0248 -->
- **PROCEED / PROCEED WITH NAMED CHANGES:** Lane 1 posts the withheld
  Implementation Spec as a follow-up comment (incorporating any named
  changes). Lane 2 then starts on **`Implement H<N>`**, or on seeing that
  spec comment through its comment watch, never on the verdict comment, which
  is posted first. Lane 2 implements from the
  newly-posted spec — no re-submission, no second review pass. **REFORGE:**
  the named flaw goes back to Lane 2 for one revised plan; if the second
  plan still draws REFORGE, that is an escalation to HITL, never a third
  review round. Same no-thrash cap as the Pre-Flight Second Read.
<!-- /R-0248 -->
<!-- R-0249 -->
- A plan-first issue where Lane 2 starts implementing without a
  posted-and-reviewed plan is a protocol violation, same class as skipping
  the HITL close gate — file it per § STANDING-RULE VIOLATIONS GET FILED
  in `rules/universal-agent.md`, do not just note it in a gate comment.
<!-- /R-0249 -->

**What this does not cover:** faithfulness of Lane 2's later completion
reports to the approved plan (verification-honesty, governed by
verify-live-not-source and Lane 1's full-diff review) and acceptance-
criteria defects in the issue itself (Lane 1/epic scope). HRSE2 #233's
false-completion-report rounds and its "passes twice consecutively"
contract error would not have been caught here — see the ADR for the full
honest partial-credit accounting.

## GitHub Comment Formatting — Every Lane, Every Post

Real incident, twice in one night: on HRSE2 #234 and #235, Lane 2's
completion comments arrived with swallowed/mangled code blocks — content
posted via an inline `gh issue comment --body "$(cat <<'EOF' ... EOF)"`
heredoc containing nested triple-backtick code fences collided with
GitHub's markdown parser and lost content, making the comment unreadable
without independently re-verifying every claim from scratch. This is a
mechanical formatting bug, not a judgment call — fix it as a standing rule,
not a subagent.

<!-- R-0250 -->
**Any lane posting a comment containing a code block:**
1. Write the comment body to a file first, then post via
   `gh api repos/OWNER/REPO/issues/N/comments -F body=@<path>` (REST — see
   harmonic-forge#220; PR comments use the equivalent `pulls` path) —
   never an inline heredoc with nested backticks.
2. **Self-check before considering the post done:** fetch the comment back
   (`gh api repos/OWNER/REPO/issues/comments/<id> --jq .body`, REST, or
   equivalent) and confirm it rendered legibly — no swallowed code blocks,
   no stripped content. This is the verify-live-not-source standard
   applied to a lane's own GitHub output, not just to code behavior.
<!-- /R-0250 -->

## GitHub Account Scoping — Every Lane, Every Command

Core rule, incident record, and `gh-as` usage: see `universal-agent.md`'s
"GitHub account scoping — never `gh auth switch`" section (harmonic-forge#170
dedupe — this was a near-verbatim duplicate).

<!-- R-0251 -->
Residue not covered there: one-time setup is `gh-as --init <account>`;
`gh-as --list` shows each configured slot and the identity it actually
resolves to. **`gh-as` refuses to run** if a slot is unconfigured, its
token is expired, or the slot's authenticated identity doesn't match its
name — a command cannot silently execute against the wrong account
because a token was replaced out of band.
<!-- /R-0251 -->

## Team Topology

| Role | Person | Responsibility |
|---|---|---|
| Platform owner | Marc | Owns `harmonic-forge`; sets golden paths; merges platform PRs |
| Feature delivery | Kyle (CymaGraph/HRSE2), Greg (Ke'nekted) | Consume golden paths; run the 3-lane loop locally; never edit platform rules directly |
| Product demand | Shawn | Defines acceptance criteria on issues; approves shipped features |

<!-- R-0252 -->
**Tool choice per lane is a per-collaborator decision, not a platform mandate.**
Kyle, Greg, Ajit, and future collaborators each pick whichever tool they
run for Lane 2/Lane 3 on their own machine — Claude Code and Codex are the
current known examples (the Gemini CLI is retired, harmonic-forge#1113);
not an exhaustive list. What's non-negotiable
regardless of tool choice is the protocol
itself (see the note under the lane diagram above): independent-eyes
gating, no lane closes/merges on its own (two named exceptions: R-0351 and R-0415),
and — per the Lane 3 note above — mechanical enforcement of the
never-fixes-anything rule wherever the chosen tool supports it, not prose
alone.
<!-- /R-0252 -->
