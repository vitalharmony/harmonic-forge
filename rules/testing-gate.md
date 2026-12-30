# Lane 3 Test Gate — Standard Path

Applies to backend and full-stack tickets. See `frontend-ui-golden-path.md`
for the UI-only variant.

| Metric | Threshold | Enforced by |
|---|---|---|
| Test pass rate | 100% | Lane 3's gate: the `merge-record` status blocks a merge whose newest Lane 3 report is not a PASS |
| Test spec approval | HITL (Tech Lead) | Required before test execution begins |
| Max auto-fix retries | 3 | Escalates to Tech Lead on failure |

## Rules

<!-- R-0123 -->
1. Lane 3 receives the GitHub issue spec independently and writes its test
   spec from the issue's acceptance criteria — **it must not read Lane 2's
   implementation first.** Reading the code before writing tests produces
   tests that describe what the code does, not what the ticket required
   (test collusion). The issue is the oracle.
<!-- /R-0123 -->
<!-- R-0124 -->
2. The test spec goes to the Tech Lead for HITL approval (see
   `templates/hitl-test-review.md`) before any test executes.
<!-- /R-0124 -->
<!-- R-0125 -->
3. **Immediately after HITL approval, before Lane 3's first execution
   attempt, Lane 1 sweeps every test case in the approved spec for
   environment/fixture readiness** — what each TC actually needs to run
   (disposable containers, live local services, worktree-local config
   files, installed dependencies/browser binaries, etc.) — and provisions
   or verifies all of it in one pass. This is a Lane 1 responsibility, not
   Lane 3's: Lane 3 is generally barred from building/starting fixtures
   itself (see rule 8 and the state-changing-execution boundary in
   individual test specs). Skipping this step means each missing
   prerequisite is discovered reactively, one gate attempt at a time — the
   incident that prompted this rule (HRSE2 hrse#330, harmonic-forge#80,
   2026-07-21) cycled through branch-checkout, container-networking,
   missing-venv/.env/Chromium, and missing-fixture blocks across five
   separate rounds before this sweep step existed. Do the sweep once, up
   front, not as a retry loop.
<!-- /R-0125 -->
<!-- R-0126 -->
   - **The sweep also covers structural preconditions on the code itself,
     not just fixtures/environment** — does the implementation's own
     trigger condition, branch/merge state, or deployment position mean
     Lane 3 *cannot* observe a real live execution yet, independent of
     whatever fixtures are ready? Concretely: a CI job gated on
     `if: push to main` cannot be live-tested from an unmerged branch; a
     feature behind a flag/config that isn't set anywhere yet cannot be
     live-tested until it is. This class was missed even after rule 3
     existed (harmonic-forge#82, 2026-07-21 — Lane 1 swept fixtures/
     secrets but not the workflow's own `push`-to-`main`-only trigger
     condition, caught only because the operator asked "are you sure?" a
     second time). State explicitly in the sweep write-up whether each TC
     is executable as-is, or names the specific human-attended action
     (merge, deploy, flag flip) still required before it can run — don't
     let "the fixture is ready" stand in for "the test can actually run."
<!-- /R-0126 -->
<!-- R-0471 -->
   - A sweep whose data-write case runs last requires the read-side cases over that data to run again after the write, with real rows present.
<!-- /R-0471 -->
<!-- R-0127 -->
   - **Post the sweep as a structured checklist in the handoff/gate
     comment** (one line per TC: executable-as-is, or the named blocking
     action), not a prose paragraph — matches the evidence-not-prose
     standard in rule 4 below, and see `3-lane-protocol.md`
     § Pre-Handoff Precondition Trace for the same discipline applied
     before Lane 2's implementation, not just before Lane 3's gate.
<!-- /R-0127 -->
<!-- R-0128 -->
   - **Mechanically required format (hrse#389, added after this rule
     failed to hold as prose twice — hrse#387, harmonic-forge#82):** the
     comment's heading must be exactly `## Gate-readiness sweep —
     <PREFIX><N>` (e.g. `## Gate-readiness sweep — H164`). **Lane 3 —
     either tool — must verify this comment exists on the issue thread,
     posted after the test-spec HITL-approval comment, before executing
     any TC. If absent: STOP immediately, execute nothing, report
     BLOCKED naming the gap.** This shifts the check from "trust Lane 1
     remembered" to "Lane 3 verifies before starting" — see each project's
     Lane 3 skill/directive file (e.g. HRSE2's
     `.claude/skills/lane3-gate/SKILL.md` and `AGENTS.md`) for the
     identical rule stated at the actual entry point.
     **The sweep leads with `Write tier <R|W|P>` — exactly one literal
     letter, the ceiling of every TC's tier. Prose ("mixed", "read-only")
     matches nothing and BLOCKs identically to omitting the line.**
     **Lane 3's spec carries the same declaration** (one unfenced `Write
     tier: R|W|P` line): auto-AE reads the tier from the spec, and
     `post_lane_discussion.py` refuses a spec without one
     (harmonic-forge#947). The spec also carries one fenced `lane3-spec` JSON
     block listing each case's `id`, `run` command and `helpers` (the absolute
     paths of the testplan files the case runs, `[]` when none), and for a W or P spec a
     `graph` key with the provisioning command and a bolt/neo4j URI (W only:
     `{"none": "<reason>"}` when no case touches a graph); the same poster
     refuses one without (harmonic-forge#1342), for example (copy as is; the
     opener must sit at column 0):

```lane3-spec
{"cases": [{"id": "TC1", "run": "python3 -m pytest -q tests/x.py", "helpers": []}]}
```

     `check_lane3_ready.py` validates the `l1-post` footer, never the
     heading: confirm the byte-exact heading independently — "ready" from
     that tool is necessary, not sufficient.
<!-- /R-0128 -->
<!-- R-0405 -->
A sweep, AE or ready-for-l3 is composed from this file and `l1_post.py`'s `LEAD_FIELDS`, with per-case evidence. It is never copied from a prior post or scratch file.
Each case's evidence names the command it ran, on its own line in the item: ``Ran: `<command>` ``, matching a Bash call earlier in the session that exited 0, or the `carried forward, not re-run: <link>` form, whose link is a URL or comment id. A backgrounded call is not evidence (harmonic-forge#1293). Nor is a call whose exit 0 does not prove the command ran: only `&&` and redirections may join its commands, so a piped, `;`-joined, `||` or `&` test run, or one using a reserved word, a command substitution or a builtin other than `cd`, reads as unbacked.
Each helper a case declares in the spec's `helpers` also gets its own line in that case that is exactly ``Ran: `cat <declared path>` ``, compared as a whole line, so a carried-forward case reads its helpers again; `l1_post.py` refuses the sweep otherwise (harmonic-forge#2007).
<!-- /R-0405 -->
<!-- R-0335 -->
   - **The sweep leads with its own summary block, above any evidence
     (harmonic-forge#472).** Three bold-labelled lines directly under the
     heading, before the first `###` section or `<details>` block:

     ```markdown
     ## Gate-readiness sweep — H164

     **Readiness:** all 9 cases executable as written.
     **Blockers:** none.
     **Next:** Lane 3 executes, then reports PASS/FAIL.

     Write tier: R

     ### Per-case readiness
     1. TC1 — ready: dry-run mode live-verifiable, no writes.
        External calls: none
     ```

     Readiness/blockers/next, **not** verdict/finding/next: a sweep is a
     PRE-execution artifact, so it has no verdict and rule 3's own
     fabricated-outcome check refuses one. `l1_post.py`'s `validate_lead`
     enforces this and refuses a sweep that buries its assessment — this
     paragraph documents an enforced rule rather than asking a lane to
     remember one.
<!-- /R-0335 -->
<!-- R-0336 -->
   - **The AE leads with what it authorized and what happens next.** Two
     lines, same position, same enforcement:

     ```markdown
     ## AE — H164

     **Authorized:** the spec in issuecomment-5548514543, against
     `feat/164-thing` @ `d5339ca`.
     **External calls authorized:** none
     **Next:** Lane 3 executes the approved cases and reports.
     ```

     An AE grants permission; it reports no finding, and it is not asked
     for one. Forcing it into a verdict/finding template produces a heading
     that lies.

     **External calls are structured fields, never prose
     (harmonic-forge#1115).** Every case the spec's `classes=` footer marks
     `live` carries one sweep line of its own, `External calls: none` or
     `External calls: <c1>; <c2>`; the AE carries one
     `External calls authorized:` line in the same grammar. Each entry is
     `llm:<provider>`, `paid-api:<name>` or `message:<channel>`
     (`[a-z0-9-]+`, e.g. `llm:anthropic; paid-api:tavily`), and any other
     text on either line is refused. `l1_post.py` requires the AE's set to
     equal the union of the sweep's live-case sets on the same SHA, checked
     at AE time and at sweep time. The **Authorized:** line is for humans;
     no tool reads it for calls.

     **What a spec needs the AE to name, it flags on one line
     (harmonic-forge#1179):** `**AE by name:** none` or
     `**AE by name:** TC1: <what>; TC2: <what>` (an install, a free lookup
     outside the call grammar, a widened scope). The AE answers on its own
     `**AE by name:** TC1, TC2` line. `l1_post.py` refuses an AE or sweep
     that leaves a flagged case neither named nor carried forward. A
     standalone `--kind ae` after a sweep on the same SHA is refused: post
     `--kind ae-and-sweep`, so a sweep always follows the newest AE.
<!-- /R-0336 -->
<!-- R-0366 -->
   - **A partial AE carries the other cases forward.** When an AE
     authorizes only some of a spec's cases (an amended spec, a Lane 1
     spot-check, a TC unblocked after a PASS), the sweep still lists every
     spec case, because `validate_sweep` requires the exact set. Each case
     not being run reads `n. TCn — carried forward, not re-run: <evidence
     comment link>; code at <sha> unchanged since.` Never begin with
     pass/fail (`SWEEP_FABRICATED_OUTCOME` refuses it). The AE's
     **Authorized:** line names only the cases to run. **Lane 3 executes
     only the AE-authorized cases**, and reports each carried-forward case
     as cited from its linked evidence, not as re-executed.

     ```markdown
     ## Gate-readiness sweep — H2115

     **Readiness:** all 5 cases from the referenced spec accounted for —
     1 ready to execute, 4 carried forward.
     **Blockers:** none.
     **Next:** Lane 3 executes TC2 only, then reports; TC1/TC3/TC4/TC5
     are not re-run.

     Write tier: W

     ### Per-case readiness

     1. TC1 — carried forward, not re-run: evidence already in the
        original PASS (issuecomment-5875014148). Code at `9cb2f62f`
        unchanged since.
     2. TC2 — ready to run: `mise run gate-disposable-graph load`, then
        `mise run gate-restart --tier w`. ...
        External calls: none
     3. TC3 — carried forward, not re-run: evidence already in the
        original PASS (issuecomment-5875014148). Code at `9cb2f62f`
        unchanged since.
     4. TC4 — carried forward, not re-run: ...
     5. TC5 — carried forward, not re-run: ...
     ```
<!-- /R-0366 -->
<!-- R-0129 -->
   - **A dependency present only via an undocumented ad-hoc install (not
     declared in the project's actual manifest — `requirements.txt`,
     `package.json`, etc.) is itself a sweep finding**, not something to
     silently install and move past — it means every *other* environment
     (a fresh Lane 3 worktree, a rebuilt container) is one dependency
     short of working (hrse#325: `pytest` ran in the main dev venv for
     months, never declared anywhere, so the first fresh gate venv to
     need it failed cold).
<!-- /R-0129 -->
<!-- R-0434 -->
   - **A repo whose `projects.toml` protocol table sets
     `lane3_preflight_task` owes a task by that name that checks every
     `lane3-begin` refusal checkable without side effects before the gate
     starts** (pins, the gate graph's lease status, port ownership). A
     repo without the key owes nothing under this rule; the sweep refuses
     when the key names a task Lane 3's worktree does not have
     (harmonic-forge#1409).
     The task checks readiness only: it never requires the sweep it gates,
     or the AE posted with that sweep, to exist yet (R-0128 checks both at
     Lane 3 entry). The task that runs is the one defined in Lane 3's
     checkout at sweep time, with the target commit passed to it only as
     `LANE3_TARGET_SHA`; a task or check that the target commit itself adds
     takes effect only once Lane 3's checkout carries it. A gate stopped by
     a refusal the task's definition does not check is a gap in the task,
     filed against the repo, whatever the timing (hrse#2786's gate stopped
     at the lease after its sweep passed; hrse#2788 closed that gap). Only
     a refusal the task does check, and that passed at the sweep, counts
     as a later change rather than a gap.
<!-- /R-0434 -->
<!-- R-0130 -->
4. After approval, Lane 3 executes tests against Lane 2's implementation.
   Live execution only — an "Evidence type: Source" citation (Lane 3 read
   the code and reasoned it should pass) does not satisfy this gate. Every
   check needs an actual run: a request/response, a log line, a before/after
   count.
<!-- /R-0130 -->
<!-- R-0131 -->
   - **Each check's gate report carries the evidence artifact itself, not
     just a prose claim that live execution happened** — the pasted
     command+output for an API/DB check, the log excerpt with timestamp, a
     screenshot/short recording for a UI check, the actual query output for
     a before/after count. A claim without its artifact does not satisfy
     this rule any more than a source-code citation does.
<!-- /R-0131 -->
<!-- R-0132 -->
   - Artifacts too large to paste into the issue comment go to
     `~/Harmonic_Projects/testplan/{issue}/`, with the gate comment linking
     the filenames — the same directory Lane 3 already uses for test
     plans/results, now also the artifact home.
<!-- /R-0132 -->
<!-- R-0133 -->
   - **When a TC's acceptance criterion is that a data-modifying write
     path actually *ran*, the pasted artifact must include the concrete
     before/after counts** — for hrse#849 that was "217/219 candidates
     resolved and written (106 inbound, 111 outbound), 2 genuinely
     indeterminate". This is a specialization of the artifact
     requirement above, not a new obligation: for a migration, "the
     actual query output for a before/after count" *is* the evidence.
     Once posted, apply the `migration-executed` label — that label, not
     the gate report, is what permits the issue to close (hrse#859).
     The gate report attests that test cases executed, which is a
     different claim from rows having changed.
<!-- /R-0133 -->
   - This exists so Lane 1's HITL step-5 review ("confirm every claim is
     backed by live execution") means inspecting an attached artifact, not
     trusting prose that live execution happened — the same
     verify-live-not-source discipline applied one level up, to the gate
     report itself.
<!-- R-0134 -->
   - **A designated, disposable test-identity's own auth token is
     sanctioned live-execution proof for a TC whose acceptance criterion
     is backend behavior, not the login flow itself** — Lane 3 does not
     need a spec amendment or fresh HITL approval to use one (HRSE2
     hrse#603, after Lane 3 correctly declined to improvise a bypass of
     the sanctioned auth flow on hrse#598 absent explicit spec cover).
     Concretely: if a project provisions a fixture like a designated
     `*_TEST_USER`/`*_TEST_PASSWORD` pair and a script that trades it for
     a bearer token (see HRSE2's `scripts/get_test_token.py` and its
     `.claude/rules/hrse2-extended/verification.md` section for a worked instance), a TC that asserts
     "endpoint X behaves correctly given a valid authenticated caller" is
     satisfied by that token directly — no separate proof that the token
     came from the real login/PKCE/SSO UI flow is required, because the
     application code under test cannot tell the difference and doesn't
     claim to care. This does **not** extend to any TC whose acceptance
     criterion *is* the login/auth flow itself (a browser SSO/PKCE/OAuth
     UI test, or anything verifying the identity-provider round trip) —
     those still require the real flow, unaffected by this carve-out. The
     credential side stays narrow too: only a credential the project has
     explicitly designated disposable/test-only qualifies — never a real
     user's credential, never anything resembling a production identity.
<!-- /R-0134 -->
<!-- R-0135 -->
5. If tests fail, Lane 3 may attempt up to 3 auto-fixes **of its own test
   spec/fixtures** (a bad assertion, a stale fixture, a wrong selector) — 
   **never of the application code under test.** A 4th consecutive failure
   on the same root cause escalates to the Tech Lead rather than retrying
   further. If the failure traces to a genuine bug in the implementation
   (not the test), that is not an auto-fix case at all — stop and report it
   as a gate finding, same as rule 6's style-pass violations, regardless of
   how trivial or obviously-correct the fix would be. See
   `3-lane-protocol.md`'s Lane 3 section for the full rule and the incident
   that prompted this clarification (HRSE2 #176).
<!-- /R-0135 -->
<!-- R-0136 -->
6. Once tests pass, Lane 3 performs a style/refactor pass per the project's
   own rules (`CLAUDE.md`/`AGENTS.md`, `.claude/rules/`), then is unblocked to commit. **This pass is
   report-only — Lane 3 identifies violations, it does not fix them,
   whether the violation is pre-existing or was introduced by the change
   just gated.** Implementing a fix (even a small one, even one that only
   compresses lines to get back under a cap) is Lane 2's job. If the
   gated change itself introduced a violation (e.g. a file passed the size
   threshold with no size analysis), Lane 3 reports it as a gate finding for
   the Tech Lead to route back to Lane 1/Lane 2 — it does not edit the file
   itself to clear its own finding. See `rules/universal-agent.md`'s no-ad-hoc-fixes
   rule — this applies to Lane 3 exactly as it does to Lane 1.
<!-- /R-0136 -->
<!-- R-0137 -->
7. If any check truly cannot be live-verified in the current environment
   (e.g. no browser available for a UI check), Lane 3 must say so explicitly
   rather than substituting a source-code citation — a partial, honest result
   is acceptable; a disguised one is not.
<!-- /R-0137 -->
<!-- R-0138 -->
8. **Fast-fail on external blockers.** If a live check is blocked by a
   genuine external dependency — a bug in another open issue this ticket's
   verification requires, a missing precondition, an environment gap that
   isn't this ticket's to fix — Lane 3 confirms the blocker is real with the
   minimum evidence needed (one clean repro, not exploratory workarounds),
   then stops and reports it as a gate finding **immediately**, not after
   attempting workarounds, mocks, or alternate verification paths to route
   around it. This is distinct from rule 5 (Lane 3's own test-spec issues) —
   an external blocker in another lane's work is never something to route
   around, mock past, or retry; it is always an immediate stop-and-report.
   See `3-lane-protocol.md`'s Lane 3 section for the full rule and the
   incident that prompted it (HRSE2 #204).
<!-- /R-0138 -->
<!-- R-0139 -->
9. **Provision a live preview before asking for browser evidence on an
   unmerged change — don't wait for the operator to notice nothing's
   there.** A UI-visual acceptance criterion (color/theme, layout,
   favicon/icon rendering, anything a jsdom/build check can't cover) needs
   a real browser pointed at the actual change — but an implementation
   sitting on Lane 2's local branch, pre-merge, isn't reachable by the
   operator's normal browser tab at all. Real incident (HRSE2 #400,
   2026-07-27): Lane 3 correctly reported TC4-6 BLOCKED pending browser
   evidence; the operator checked the live app, saw nothing (because the
   change wasn't merged), and had to ask for a preview to be set up as a
   separate step. On a project with per-worktree port isolation (HRSE2
   #341's `.mise.local.toml` mechanism, or equivalent), the handoff for
   any issue with a real-browser TC should include, up front: the exact
   preview URL (isolated port, not the operator's main dev port) and the
   exact command to bring it up (e.g. `cd <lane-worktree> && mise run
   restart --no-bump --no-git`), so the operator can open one tab and
   look, not diagnose why the main app looks unchanged. This is a Lane 1
   handoff-authoring responsibility, not something Lane 2/3 improvise
   after the operator asks.
<!-- /R-0139 -->
<!-- R-0470 -->
   - A handoff or `ready-for-l3` whose gate needs live web testing names the tool (claude-in-chrome or Playwright) and a registered dev port that was checked free when the artifact was written.
<!-- /R-0470 -->
<!-- R-0140 -->
   - **Capture the evidence yourself when you can.** If the
     Claude-in-Chrome browser tools are available to the session, Lane 1
     takes the screenshot rather than deferring every operator-environment
     TC to the human. This sits inside Lane 1's smoke-test-level
     live-verification scope, not in tension with it: the evidence is
     something Lane 3 is structurally incapable of producing (it has no
     browser), not a re-check of something Lane 3 already covered.
<!-- /R-0140 -->
<!-- R-0469 -->
   - A browser check is reported not executed only after the claude-in-chrome connection was retried and the project's local Playwright install tried and shown unusable; one tool's failure is not absence, and is not an R-0138 external blocker until both are.
<!-- /R-0469 -->
   - **Tab-group isolation.** The extension drives only tabs in its own
     MCP-managed tab group — not the operator's regular open tabs, even in
     the same Chrome profile. To reach an already-authenticated session,
     don't try to attach to the operator's tab; navigate your own MCP tab
     to the same URL. Cookies are shared per-origin within a profile
     regardless of which tab opened them.
   - **Per-worktree ports don't retarget a frontend's API base URL.**
     Port-isolation mechanisms control what each service *binds to*; they
     do not rewrite a client-side absolute API origin. A `.env`/
     `.env.example` pinning something like
     `VITE_API_BASE_URL=http://localhost:8002/api` silently defeats the
     isolation — every lane's frontend keeps calling the *main* checkout's
     backend, surfacing as intermittent `Failed to fetch`/503s that read as
     "the backend isn't up" when it is, just on another port. Setting that
     absolute override to a cross-port value instead introduces a second
     silent failure (CORS-blocked cross-origin `fetch`). In a Vite-proxy
     setup the fix is to leave the absolute override unset so the client
     falls back to same-origin relative requests, and let the proxy's own
     backend-target variable do the routing. Rule out this class of
     misconfiguration before concluding a worktree backend is down.
     (Still live in HRSE2 as of 2026-08-12: `frontend/.env.example` pins
     port 8002.)

## Live UI test cases: read the flow source before scripting (harmonic-forge#1390)

<!-- R-0433 -->
At the gate, once a live UI test case is authorized to execute (R-0128, or the variant's own authorization) and before scripting it, Lane 3 reads the source of every component and handler the flow touches, writes the full step list, rehearses each side-effect-free step on the disposable graph when the spec names one (otherwise only the steps that have no side effects, against the target the authorization names), and runs any bounded-spend action (an LLM call, a paid API, a delete) last; the spec itself is still derived without reading Lane 2's implementation (R-0123); a check asserts the specific element, never a word matched anywhere in `body`.
<!-- /R-0433 -->

## A green local gate is necessary and NOT sufficient — CI is the second required signal (harmonic-forge#504)

<!-- R-0354 -->
**A Lane 3 PASS may not be posted while the PR's own required checks are
failing, pending, or absent.** The local gate and CI are two signals and the
merge has to survive both; only CI runs in the environment the merge actually
lands in. A PASS must state the head SHA it gated and the CI conclusion
observed for that SHA, so a reader can tell what was checked rather than
trusting the verdict. Checks that have not completed — including a commit with
**no** check runs at all — make the correct verdict `BLOCKED`, not `PASS`:
waiting is the behaviour, not a judgment call. Enforced by
`tools/gh/gate_ci.py`, called from `post_lane_discussion.py` for any body that
IS a gate report — recognised by its `## Lane 3 Gate Results` heading, exactly
as `lane_state.py` recognises one, and NOT by the `--kind` the author passed.
FAIL and BLOCKED are never gated, because a check that can silence a failure
report is worse than none.

**Coverage spans every route in the repo where the hook is wired
(harmonic-forge#565).** `gh issue comment --body`/`--body-file` and
`tools/gh/post_comment.py`/`mise run post-comment` (bare, `gh-as`-wrapped,
and `mise r`-aliased) are now checked too, by a `PreToolUse` hook
(`tools/hooks/enforce_gate_ci_on_raw_post.py`, in the lane hook set and in this repo's own
`.claude/settings.json` and `.codex/hooks.json`) that reuses the same
`gate_ci.looks_like_a_gate_report()`/`check_gate_result()` this section
already names — body recognition, not a per-tool `--kind` flag, exactly as
above. Lane 3's raw-post freedom is unchanged: this adds a content check at
the two open routes, never a route restriction.
`post_lane_discussion.py` is not re-checked by this hook — it already guards
itself in-script — so there is exactly one enforcement point per route, never
two answering the same question from different code.

**R-0353 still applies: the authoring repo is not the shipping surface.**
Wiring this hook into harmonic-forge's own settings covers sessions working
in harmonic-forge itself. It does NOT reach a session in a consuming repo
(HRSE2, cymagraph-infra, openclaw-projects) — most Lane 3 gate reports are
posted from exactly there. Each consuming repo needs the same hook line
added to its own tracked `.claude/settings.json`, the same way
`deny_lane3_ae_self_post.py` already had to be. That propagation is
explicitly NOT done by this change — it is named here rather than silently
assumed, so this paragraph does not repeat #565's own original defect of
claiming coverage it does not have.

**A PASS also covers a later SHA named by a `carry-forward` that `l1_post.py`
accepted (harmonic-forge#1036): the same change as the gated SHA, CI green
on that SHA.** `l1_post.py --kind carry-forward` (Lane 1 only, `LANE=1`) re-derives
every condition live before posting: the named comment is this issue's newest
gate report, verdict PASS, `Head-SHA` equal to `--from-sha`, `body-sha256`
present and intact; the new SHA is the `origin/<branch>` head and contains
`origin/main`; `preclose_passes.accepts` holds: replaying the gated commit onto the new
head's merge-base with `origin/main` is clean and gives exactly the new
head's tree, `package.json` `"version":` lines and `package-lock.json`'s two
top-level version lines aside (a difference in a regenerated file refuses); CI on the new SHA is green under the required checks; and the issue
is not `tooling-exception`. Any other difference refuses, and the new SHA goes
to Lane 3. A hand-typed `kind=carry-forward` footer is indistinguishable from
an accepted one, so the merge step re-runs the same checks
(`python3 tools/gh/_carry_forward.py check --repo R --issue N --branch B`,
R-0390).
<!-- /R-0354 -->

### Why this is a check and not a line of guidance

2026-09-07, measured: a gate returned **PASS at 00:12**, CI reported
**failure at 00:13 on the same code**, and `main` stayed red for three hours
across two merges with no lane noticing.

The three failures read the operator's live `~/.claude/settings.json`. On this
machine the key exists and the assertions hold; on a runner it does not and
they fail. **Lane 3 runs on the operator's machine**, so the gate is
*structurally* incapable of catching that class — and that class is exactly
what gets written when the feature under test IS operator-local state, as it
was. Lane 3 executed its spec correctly and the spec passed. The gate's
environment is simply not the environment the merge has to survive.

So this rule could not be a sentence saying "also look at CI." This repo's own
repeated finding is that prose compliance degrades under context pressure, and
a long gate run is that pressure. #504's AC1 says it outright: *a prose
instruction alone does not satisfy this.*

### The general shape, so it is recognisable elsewhere

**A verification asserts against an endpoint, and the endpoint that matters is
the last one, not the first one convenient to read.**

An independent witness, one week and one domain away: a QA brief describing an
AI-generated suite passing 14 of 14 while the application charged the wrong
amount, because the prompt asserted what the screen *displayed* and never what
was *charged*. The fix was one line — *follow the money all the way through.*
Structurally identical to `00:12 PASS -> 00:13 CI failure`: the gate asserted
the first green thing it could read.

The corollary that catches the next instance: **"no signal yet" is not "no
problem."** An empty check list is not a green one. That mistake was made
again while implementing this very issue — a wait-loop tested "every check has
completed", an empty list satisfied it vacuously, and it reported done on a PR
whose CI had not yet registered.

### AC6, answered rather than assumed: does a green PR check guarantee a green `main`?

**No, and the rule above is deliberately scoped to the PR's checks anyway.**

A PR's checks run against a *merge preview* — the head merged into the base at
that moment. Two things break the guarantee: the base can move between the
check and the merge (semantic conflict, where both sides are individually green
and their combination is not), and a squash merge produces a commit that no CI
run has ever seen.

That is a real gap and it is NOT closed here, because closing it means gating
on a signal that does not exist until after the merge — which cannot be a
precondition of merging. What closes it is noticing afterward, which is a
different mechanism (watching `main`'s own CI and reacting), and a different
issue. Recorded here so the next reader knows the scope is a choice rather than
an oversight: this rule removes the case that actually bit, where the PR's own
checks were red and nothing looked.

## The CI standard every onboarded repo meets — `verify` runs `ci-check` (harmonic-forge#802)

The section above establishes that CI is a required signal. This section
defines what that signal actually has to be: a repo with zero workflows, or a
workflow whose `verify` job mirrors `check`'s commands by hand, both satisfy
the letter of "CI exists" while leaving `gate_ci.py` unable to ever post a
PASS (a repo with no workflow) or drifting silently from the local gate (a
mirrored command list — the exact failure that turned hrse's `main` red three
times, hrse#972/#2010).

<!-- R-0367 -->
**Every onboarded repo declares `[tasks.ci-check]`: the complete, CI-runnable
subset of its verification — offline, no credentials, passing on a clean
`ubuntu-latest`.** `[tasks.check]` is `depends = ["ci-check"]` plus whatever
machine-local steps that runner cannot run (a live service, `$HOME`-relative
state, a private sibling checkout), each carrying a one-line reason. The
repo's CI runs a job named `verify`, triggered on `pull_request` (and `push`
to `main`), whose only step of consequence is `mise run ci-check` — never a
mirrored list of the same commands. A repo whose CI instead re-verifies
`check`'s own command set against a parity tool (hrse's
`ci-parity-check-command-sets`) declares that task name as `ci_parity_task`
in its `projects.toml` protocol block instead of defining `ci-check`; that
declared variant satisfies this rule exactly as `ci-check` does.

**A skip inside a shared gate tool is keyed on its input being absent, never
on `CI=true`.** `platform_link_report.py`'s drift check and
`context_budget_ratchet.py`'s ratchet each protect a real invariant in every
repo that imports them; a `CI=true` branch inside either would disarm that
invariant in *every* onboarded repo's CI at once, not just the repo whose CI
genuinely cannot satisfy it. The correct shape is the one `ci-check`/`check`
already gives: the machine-local step simply is not IN `ci-check`, so CI never
calls it at all — nothing inside the tool needs to know it is running in CI.

**Requiring `verify` on `main` is a per-repo
operator decision, not something this rule or onboarding enforces.**
`forge-onboard`'s `check_ci` confirms the workflow exists and runs the right
command; a separate, WARN-only `check_branch_protection` reports whether
`main` actually requires `verify` (the job name, even for a repo that declares
`ci_parity_task`), and a WARN never blocks onboarding or gates
anything — see `tools/onboard/forge_onboard.py`.
<!-- /R-0367 -->
