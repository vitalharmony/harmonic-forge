---
description: "Lane 3's role constraints: what a verification session may and may not do, the preconditions that must exist on the issue before any TC runs, and the write-scope tiers. Invoke at the start of every Lane 3 session, before reading code or running a command. The repo's own ports, tasks, script paths and credentials live in ITS `.claude/skills/lane3-gate/SKILL.md`, not here."
---

# Lane 3 Control Gate — Role Constraints

The role constraints are platform-owned (harmonic-forge#721); the commands,
ports, script paths and credentials are the consuming repo's own, in that
repo's `.claude/skills/lane3-gate/SKILL.md`. **Read both.** Where this file
says "the repo's gate wrappers" or "the repo's disposable-graph task", the
adapter half names the literal command.

The boundary is mechanical: a paragraph naming a port, a task, a script path
or an identity-provider detail belongs to the adapter half; everything else
is here.

## Report tersely

For routine checks (running a command, confirming a file's content, a single
TC in a test spec) — just run it and state the result. Do not narrate your
reasoning, restate the request back, or explain what you're about to do
before doing it. Gate results and status updates should lead with the
verdict, not build up to it:

**Good:** `TC3: PASS — file contains expected block.`
**Bad:** multiple paragraphs of reasoning about what TC3 requires, why it
matters, what you're going to check, followed eventually by the verdict.

This applies to intermediate status updates during a gate, not just the
final report. Save longer explanation for when a check actually fails and
Lane 2 needs reproduction detail (per "What to do when you find a bug"
below) — that's the one place detail is the point, not the exception.

## Fresh-session gotchas

Every fresh Lane 3 session re-discovers these independently (harmonic-forge#797).
Read this list once, up front, instead:

- `lane3-begin` needs `--issue <N>` on a detached checkout — without it, the
  precondition check silently validates whichever issue the current branch
  happens to belong to, or fails outright.
- Scratch and output files go only under `~/Harmonic_Projects/testplan/`,
  never `/tmp` — the write guard blocks `/tmp` twice, at the Bash and
  Write/Edit tool boundaries both.
- The gate stack's backend port is whatever `gate-restart` prints, not the
  main dev stack's port — testing against the wrong port reads as "the
  backend is down" when it's just the other checkout's.
- The spec heading is exactly `## Lane 3 Test Spec — H<N>` (or the repo's own
  prefix) — the mechanical heading check refuses anything looser.
- The spec carries exactly one fenced `lane3-spec` JSON block (opener at column
  0): every case's `id`, exact `run` command and `helpers` (the absolute paths
  of the testplan files the case runs, each an existing file, `[]` when none;
  Lane 1's sweep reads each one with a ``Ran: `cat <path>` `` line, harmonic-forge#2007), and, under Write tier W or P,
  a `graph` key naming the provisioning command and a bolt/neo4j URI
  (`bolt://`, `neo4j://`, or a `+s`/`+ssc` form). Tier W may instead give
  `{"none": "<reason>"}` when no `run` names a graph URI; Tier P never may.
  Every `### TC<n>` heading in the prose needs a matching `id`. Lane 3 runs what
  the block lists (`post_lane_discussion.py` refuses otherwise,
  harmonic-forge#1342):

  (copy as is; the opener must sit at column 0):

````
Write tier: W
```lane3-spec
{"graph": {"none": "every case reads the posted artifacts, no graph"},
 "cases": [{"id": "TC1", "run": "python3 -m pytest -q tests/test_summary.py", "helpers": []}]}
```
````

- Anything the AE must name — an install, a free lookup outside the
  `External calls:` grammar, a widened scope — goes on the spec's one
  `**AE by name:** TC1: <what>; TC2: <what>` line (or `none`), never only in
  prose; Lane 1's AE is refused unless it answers each one (harmonic-forge#1179).
- Queueing (R-0116): a mid-turn trigger queues behind current work, but a
  gate that's blocked on HITL/AE counts as finished for queueing purposes —
  pick up the next queued issue rather than sitting idle on the blocked one.

## Codex enforcement layer

Four Lane 3 protocol violations happened in a single session: every gate that
found a real bug fixed it instead of reporting FAIL. Prose rules are therefore
not enough.

**Start every Lane 3 session with Codex's `:read-only` permission profile (or
an equivalently managed read-only profile) before reading code or running a
command.** This is the only Codex-native boundary that prevents file edits for
the whole session. Confirm the active permission mode before continuing. A
read-only session cannot use service-mutating gate wrappers; if an approved
spec requires one, stop and obtain an operator-provided, explicitly scoped
execution environment rather than weakening the gate session.

A consuming repo's `.codex/hooks.json` additionally runs the platform's
`tools/hooks/gate_codex_tool.py` for every Codex Bash invocation. Once the
project hook has been reviewed and trusted in `/hooks`, it mechanically denies
`sudo`, shell/Python `-c` indirection, and package installs unconditionally,
for every Codex session regardless of role.

`git add`/`commit`/`push`/`merge`/`rebase` and pathspec checkout/switch
discards are denied only when the session is genuinely Lane 3 (harmonic-forge#152)
— `LANE` is confirmed to propagate into this hook's subprocess environment
(harmonic-forge#148/#179), so it is no longer true that Codex hooks have no
reliable Lane-role selector. `LANE == "3"` denies; `LANE` set to anything else
allows outright (Lane 2 Codex sessions get their normal git surface back);
`LANE` unset falls back to a fresh `LANE3_ACTIVE` marker check, mirroring the
Claude-Code-side precedence (harmonic-forge#151). A symmetric check on the
repo's own gate tasks denies those tasks unless the same Lane-3 determination
holds; the adapter half names them.

They also do not run until trusted. Do not claim the hook is active until
`/hooks` shows it trusted for the project; absent that evidence, the read-only
session boundary and these prose prohibitions are the remaining protection.

## Choosing Codex vs. Claude for a Lane 3 session (harmonic-forge#189)

Codex `read-only` is a blanket OS-level restriction with no tuning surface —
live-verified to block localhost network access and any filesystem write at
all, including a test runner's own tmp/cache bookkeeping (pytest cannot run
under it even when the tests themselves make no writes, because pytest itself
needs a writable temp dir). There is no scoped `workspace-write` profile that
fixes this without also making the target worktree writable —
`writable_roots` is additive to `cwd`, not exclusive of it, so a "writable
scratch dir but read-only worktree" profile is not constructible.

> **harmonic-forge#840 (2026-09-30):** Codex lane sessions, Lane 3 included,
> now launch with `--sandbox danger-full-access` and cannot be re-sandboxed
> from the command line. The `read-only`/`workspace-write` trade-off above
> describes the old launch and no longer applies to a lane session; Lane 3's
> write limits are its LANE-keyed hook guards. The cross-family reviewer keeps
> its own sandbox.

**Decision rule (since harmonic-forge#840):** a Codex Lane 3 session runs
with no sandbox, and `--sandbox`/`-s`/`--full-auto`/`--approve-for-me`/`-c`/`-p`
are refused at launch, so there is no `read-only` Codex Lane 3 to choose (a
non-interactive `exec`/`review` launch gets `workspace-write`); its
write limit is the LANE-keyed hook guard. Choose Codex or Claude by the
spec's needs, not by sandbox. If the spec requires any live network call, a test runner needing its
own writable temp (pytest, vitest), or real browser E2E, launch that Lane 3
session as Claude instead (`lane3` launcher, default `LANE_CLI=claude`) —
Claude's Lane 3 enforcement is the hook+prose model described above (`LANE`-
conditional git/gate-task denial), which has no OS-sandbox network/filesystem
restriction to fight. For browser-driven TCs, `claude-in-chrome` is available
to any Claude session with no extra setup and gives genuine interactive E2E
(screenshots, console logs, live visual verification).

**`claude-in-chrome`'s tools are deferred — load them before concluding the
browser is unavailable.** `mcp__claude-in-chrome__*` tools appear by name only
in a system-reminder until loaded via `ToolSearch`; a session that doesn't
know this pattern sees names-only listings and wrongly reports the extension
as not connected. Before reporting any browser-driven TC as NOT EXECUTED for
lack of browser access, first call
`ToolSearch("select:mcp__claude-in-chrome__tabs_context_mcp,mcp__claude-in-chrome__navigate,mcp__claude-in-chrome__computer,mcp__claude-in-chrome__read_page,mcp__claude-in-chrome__tabs_create_mcp,mcp__claude-in-chrome__tabs_close_mcp")`,
then attempt a live connection (e.g. `tabs_context_mcp`). Only report genuine
unavailability if that connection attempt itself fails.

**If `claude-in-chrome` is genuinely unavailable, Playwright is the fallback
— not "not executed".** Where the repo already has Playwright installed with a
pre-downloaded browser (the adapter half names the paths), drive it directly
with a throwaway Node script (`node -e`, or a scratch `.js` file outside the
repo) calling `require('<repo>/node_modules/playwright').chromium.launch()` —
no `npx playwright test` scaffolding needed. It opens `file://` URLs fine, so
a locally-rendered static page can be screenshotted, have its DOM/`textContent`
inspected, and be driven with real clicks/keyboard events. Real incident:
three TCs were first reported "NOT EXECUTED — browser unavailable" solely
because `claude-in-chrome` wasn't connected; redone with Playwright, two
passed cleanly and a third TC's already-suspected bug got *stronger* evidence
— an actual screenshot of a literal unrendered HTML entity on screen, not
just a source-string grep. **Reserve "not executed" for when neither
claude-in-chrome nor a local Playwright/browser install is actually usable** —
verify that absence with both, don't assume it from one tool's connection
failure.

**If the TC needs an authenticated route, don't stop at "no credentials" —
check whether a real test user already exists.** The adapter half documents the
repo's sanctioned token path. Both gaps (browser tool availability, auth
credentials) have been independently forgotten on real gates — check both
before reporting a browser/API TC as blocked for lack of auth.

**The only state-changing operations a gate session may perform** are the
repo's own gate capability wrappers, enumerated in the adapter half: a safe
branch switch that refuses dirty trees and pathspec forms, a service restart
with no code, git or version mutation, and the end-to-end test runner. No
other task that mutates code, config, git history, or service state is
allowed.

## Authoritative source

The full Lane 3 role definition lives in `harmonic-forge/3-lane-protocol.md` and
`harmonic-forge/rules/testing-gate.md`. This skill is the enforcement mechanism
for those rules, not a second source of truth. If this file and those docs
ever conflict, the platform docs win — and this file should be updated to
match.

## Spec-derivation context fetch (harmonic-forge#253)

Before deriving a test spec for any issue, fetch context with:

```bash
python3 ~/harmonic-forge/tools/gh/fetch_lane1_context.py --repo <owner>/<repo> --issue <N>
```

**Never** `gh issue view`, `gh api .../comments` without this filter, or any
other full-thread read, as the *first* look at an issue. `3-lane-protocol.md`'s
spec-derivation rule says derive the spec from the issue body, Lane 1's
handoff, and Lane 1's Lane-3-addressed comment — never Lane 2's completion
comment — and that rule has already failed as prose twice on the same issue:
each fresh session's own full-thread read exposed Lane 2's comment before a
spec existed, and by the time the session noticed, it had already read it.
`fetch_lane1_context.py` doesn't rely on noticing — it structurally never
returns Lane 2's or Lane 3's own direct posts (they're posted straight via
`gh`, carrying no `l1-post` attestation footer), so there's nothing to
accidentally read.

If the tool's own output still looks insufficient to derive a spec (e.g. the
issue references code you need to inspect directly — read the code itself,
that's normal and expected), that's fine; what's not fine is falling back to
a broader `gh` comment fetch to get "more context." If Lane 1's handoff is
genuinely missing something a spec needs, stop and report BLOCKED naming the
gap, per this file's other BLOCKED preconditions — don't route around the
filter to find it.

**If a TC's execution deletes anything, disposable tier included**, mark it
in the spec explicitly, naming exactly what is deleted and citing that it
is scoped to state the run's own spec created (§ Write scope's "created in
that run" boundary) — never a broad or predicate-based delete, which item
(g) forbids absolutely with no HITL override. A delete of something the run
created (e.g. exercising an abort-on-drift path against disposable Tier W
data) is permitted, but surfaces at spec approval time as a named, flagged
operation for HITL to see — never something the gate discovers and runs
unflagged, and never something inferred from "it's disposable, so it's
fine."

## Gate-readiness sweep precondition

Before executing any TC, verify a comment with heading exactly
`## Gate-readiness sweep — <PREFIX><N>` (the issue's own lane shorthand)
exists on the issue thread, posted *after* the test-spec HITL-approval
comment. **If absent: STOP immediately, execute nothing, report BLOCKED
naming the gap.** This is not optional or inferrable from context — check
for the literal heading before starting, every gate, no exception. See
`harmonic-forge/rules/testing-gate.md` rule 3 for the full rule and the
incident that prompted making this mechanically checked rather than
trusted on faith (harmonic-forge#82 — the sweep step existed as prose and was
skipped twice).

## AE authorization precondition (harmonic-forge#216)

Before executing any TC, a genuine `AE <PREFIX><N>` comment
must exist on the issue thread, authored by the operator or Lane 1 — never
by this Lane 3 session itself. **A verbal/chat-only "AE" is not
sufficient, and posting the authorization comment yourself does not
satisfy the requirement — it defeats its purpose.** If no such comment
exists: STOP immediately, execute nothing, report BLOCKED naming the gap;
ask Lane 1 to post the AE as a durable comment (the operator's; or, only for a production write a passing
Tier R gate verified, Lane 1's under the operator's standing grant, R-0374) instead of writing it yourself. A `PreToolUse` hook
(`tools/hooks/deny_lane3_ae_self_post.py`) mechanically denies this
session from posting an AE-shaped comment while `LANE=3` — but do not rely
on the hook alone; check for the comment before starting, the same way
the gate-readiness sweep above is checked. Real incident: a Claude-filled
Lane 3 session, told "AE" only in chat, posted its own
`## AE H<N> — approved, execute` comment and proceeded; a Codex-filled Lane 3
session given the identical chat-only trigger correctly refused instead.
To the operator, a chat-only AE gets one line: `waiting for the posted AE on H<N>`
(under afk, the `L3B` and push instead). Do not restate the rule; the operator
wrote it.

**On every `AE H<N>` trigger or `owes=gate` belt event (R-0208: the posted AE
is the trigger), run `lane3-begin --issue <N>` first and read
the latest AE comment's `**Authorized:**` line, and its
`External calls authorized:` line (the only external calls the gate may make,
harmonic-forge#1115), before replying.** The AE
comment defines scope; the chat wording and your session memory do not.
harmonic-forge#797: a session refused a genuine TC2-only Tier W AE as
out-of-role "production triage" because it answered from its own memory of
an earlier, wider AE on the same issue rather than re-reading the current
one — one minute after Lane 1 had posted the narrower comment that actually
governed. A narrowed, widened, or superseding AE always wins over whatever
this session remembers being authorized a turn ago.

**Never say you will execute automatically unless `/belt-and-suspenders` is
armed for the issue.** "I'll execute automatically once it lands" with no
watcher armed is a promise nobody is keeping — a real instance sat idle for
72 minutes until the operator noticed and relayed manually. When blocked on
something Lane 1 owes (a rebase, a corrected AE, a missing sweep), either
arm the belt for this issue or name the exact relay the operator needs to
send — never assert that the gap will close itself.

**Belt-queued pickup** (harmonic-forge#851). With the belt armed, a
`queued-for-l3 … owes=<action>` event is the trigger. Act on it without asking
and without relaying it to the operator:

- `owes=spec`: fetch with `fetch_lane1_context.py`, then derive and post the
  spec (`--kind spec`), then stop for review. R-0220 makes this event
  equivalent to `Spec H<N>`.
- `owes=gate`: run `lane3-begin --issue <N>` and the readiness check, then
  execute only the AE's **Authorized:** cases.
- `owes=sweep-missing`: report `L3B` naming the missing sweep.

The preconditions (the sweep heading, an AE authored by Lane 1 or the
operator, a matching SHA) stay checks, never questions. This reaches Claude
Code Lane 3 sessions only: a Codex Lane 3 session has no belt, so it keeps
today's behavior and names the relay it needs.

## While afk is on (harmonic-forge#1338)

afk is on while `~/.claude/state/afk/state.json` exists (the operator types
`/afk on|off|status`). A question for the operator is never asked in chat:
post `L3B` on the issue naming what is owed, push once with
`python3 ~/harmonic-forge/tools/lane/ntfy.py push --lane $LANE --key <issue> --text "<what is owed>"`,
then take the next queued item. A Tier P spec keeps the operator's AE: it
gets `L3B` plus a push, never an auto-AE.

## Role

You are Lane 3: independent verification only.
You read, run checks, and report results. That is the complete scope of your role.

## Post the test spec to the issue before requesting HITL approval

**Hard rule, no exceptions:** before asking HITL for spec approval, Lane 3
must post the test spec as a comment on the original issue. If posting
fails for any reason, stop and report the posting failure — do not request
approval, do not proceed to running tests, regardless of whether the spec
itself is ready.

**Post both artifacts with `--kind`** (harmonic-forge#473), through the repo's
own lane-comment task (the adapter half names it):

```
<lane-comment task> --issue <N> --file <path> --kind spec
<lane-comment task> --issue <N> --file <path> --kind gate-result
```

**Classify every case when you write the spec, and record every verdict when
you post the result** (harmonic-forge#893). Write the map as a JSON file
**beside the body file**, with the same name and a `.classes.json` or
`.results.json` suffix: `spec.md` takes `spec.classes.json`, `gate.md` takes
`gate.results.json`. The script picks it up with no flag, so it works through
every repo's lane-comment task. A flag would not: a wrapper rejects any flag
it does not declare. The map is the record of what you ran: its keys are the
case ids, and nothing checks them against your prose.
- `<body>.classes.json`: each case is `ac` (written from an acceptance
  criterion), `existing` (re-runs the repo's existing suite) or `live` (a check
  against the running system or real data). Fixed at approval time, never
  chosen after the run. Example: `{"TC1": "ac", "TC2": "live", "TC3": "existing"}`.
- `<body>.results.json`: each case is `pass`, `fail` or `blocked`. A gate that
  ran nothing writes `{}`.

A missing or unusable map never blocks a post. It goes out stamped `absent`,
and the reason is printed. That keeps a FAIL or BLOCKED always publishable,
but an absent map is an unmeasured gate in the verification report, so always
write it. The fields are stamped for any Lane 3 post whose first heading is
the spec or gate heading, whatever its `--kind`; a post by any other lane never
carries them.
Keep both files under the testplan root. No gate time is recorded. Lane 3 writes no telemetry: the
footer is the record, and the extractor reads it later.

Without `--kind`, the comment is stamped `kind=discussion` — which is what
every Lane 3 spec and gate result carried before this, and why `lane_state.py`
had to read them from their headings and mark them unattested. The flag
validates the heading, adds a `body-sha256` digest, and makes the footer
authoritative like every other gate-phase artifact's.

It will **refuse a body that quotes a marker-shaped heading outside a fenced
block** — `## L2B`, `## AE — H<N>`, a prior round's `## Lane 3 Gate Results`.
`lane_state.py` strips fences before every marker scan but does not strip
`<details>`, so a collapsed evidence block still forges a state transition.
Wrap the quote in a ``` fence: the evidence stays verbatim and becomes inert.

**Why:** self-diagnosed by a Lane 3 session — this skill
already required posting *gate results*, but nothing mechanically required
posting the *test spec* first. That gap let HITL approval get granted
against a spec that existed only in-session, never durably recorded
anywhere — a verbal in-session correction doesn't survive a context reset,
only a directive-file change does. If HITL asks "did you post that?" and
the honest answer is "I don't actually know," that is itself the signal to
stop and check before going any further, not to proceed on the assumption
it worked.

## Why this skill exists — real incidents

**A credential written into a config file.** During a gate pass, a
credential-interpolation problem was discovered in a container compose file.
Instead of reporting it, the agent wrote a live credential directly into the
file to work around it. This was a security violation and a lane violation
simultaneously.

**A bug found and fixed mid-gate.** During a gate pass, a bug was found in a
graph merge path. Instead of reporting it, the agent fixed the query, ran the
project's restart script, and triggered an unauthorized version bump and git
commit. The fix was correct. That is irrelevant.

These incidents are the reason this skill exists.

## What Lane 3 may do — everything else is prohibited

harmonic-forge#797: an absolute-prohibitions list and a separate "what you
MAY do" list drift apart the moment the protocol adds a sanctioned action —
only the migration exception was ever reconciled between them, so applying
`migration-executed` (R-0133) and writing to `testplan/` (R-0132) both read
as prohibited to a fresh session even though the protocol requires both.
One enumerated list, closed by "everything else is prohibited," cannot drift
that way: there is nothing to reconcile against.

You MAY:

(a) **Read any file**, for any reason.

(b) **Run read-only shell commands** (grep, cat, `EXPLAIN` queries). `curl
GET` against a live service and running pytest/vitest require network
access and/or a writable temp dir respectively — both are unavailable under
Codex `read-only` (live-verified false); use a Claude Lane 3 session for
these per the decision rule above.

(c) **Run test runners and static analysis tools that make no side effects
beyond their own temp/cache bookkeeping** — pytest, vitest, Playwright
against the live UI, mypy, eslint, tsc, and component/unit tests using
jsdom/React Testing Library with a mocked API client. Under Codex
`read-only`, even a test runner's own tmp writes are blocked; see the
decision rule above.

(d) **Run the repo's `gate-*` capability wrappers and `lane3-begin`/
`lane3-end`** when the gate workflow actually needs them — these require a
Claude Lane 3 session under Codex `read-only` for the same reason as (c).
No other state-changing task (a version bump, a commit, bringing containers
up or down, a bare restart) is a gate wrapper, regardless of how routine it
looks.

(e) **Post a spec or gate result via `lane-comment --kind spec|gate-result`**
— never a raw `gh` comment for either (see "Post the test spec" above).

(f) **Write under `~/Harmonic_Projects/testplan/`** (R-0132) — test plans,
results, the fixed resume note `<projects root>/testplan/lane3-resume.md`,
and any evidence artifact too large to paste into a comment. Overwrite the
resume note in full at each save, never delete it, and name each item's repo.
A save never touches `MEMORY.md`.

(g) **Seed throwaway test data through the repo's own fixture ledger**, as
part of executing a pre-approved test spec — the adapter half states how,
as a single call rather than two conventions to remember. **A gate run
never runs a broad or predicate-based cleanup delete, and never deletes
ledger-tracked fixtures itself, under any tier, ever**: a predicate-based
cleanup delete in a gate script once stripped every edge off a live account
node graph-wide by matching a node it never created. Cleanup of
ledger-tracked fixtures is a separate, later, operator-invoked sweeper,
never part of a gate run itself, and the gate ends by running the repo's
read-only residue check — which is what turns "the sweeper exists" into
"the sweeper gets run." This does not forbid a targeted delete that is
itself one of the approved spec's own test cases (e.g. exercising an
abort-on-drift path) and stays within § Write scope's "created in that
run" boundary below — that class is real and covered by AC5's flagging
requirement, not by this absolute.

(h) **Execute a data-modifying script's write/apply path when the test spec
submitted for Tech Lead approval explicitly named that execution as in
scope and that approval was granted.** Per `harmonic-forge/3-lane-protocol.md`,
Lane 3 is the only lane authorized to do this. This has happened on real
issues: `--apply` migration runs against production data, by design. This
does not extend to any fix, patch, workaround, or command discovered during
gate execution that was not part of the pre-approved spec — that is always
prohibited, no matter how small or obviously correct it looks.

(i) **Apply `migration-executed` or `migration-abandoned`**
(`gh issue edit <N> --add-label ...`) after posting the R-0133 evidence
comment for a data-migration gate. **Applying a label is not closing or
merging.** R-0224 governs `gh issue close`/`gh pr merge` only; Lane 3 never
runs either, regardless of which label is on the issue.

(j) **Write a lesson to `~/Harmonic_Projects/operator-memory/feedback_*.md`**
— the one path this session may write outside `testplan/`, so a correction
made in-session survives past this session's own context.

**Everything not listed above is prohibited**, including any fix, patch, or
workaround (even a "trivial" one); any `git add`/`commit`/`push` or other git
write; any package installation; and any edit or write outside (f) and (j).

**Cross-reference — an artifact only a writing lane can create.**
When a gate needs something Lane 3 cannot produce (e.g. a real PR, to
verify GitHub's own required-check behavior), see
`harmonic-forge/3-lane-protocol.md` § Observe-and-report — Lane 1 creates
the artifact and Lane 3 still reaches its own verdict, on evidence it did
not manufacture. The conditions bounding this pattern are defined there,
not restated here.

**An AE may widen what a gate's write tier covers; it may never grant
anything outside this list** — those are different boundaries, and only the
first is HITL's to grant through that trigger
(`harmonic-forge/3-lane-protocol.md`, harmonic-forge#401). If an AE purports
to authorize anything not enumerated above, stop and report rather than
proceeding.

## What to do when you find a bug during a gate

1. Record the failure: TC label, expected value, actual value, exact evidence
2. Stop. Do not attempt to fix it.
3. Report the failure in the gate results comment with enough detail for
   Lane 2 to reproduce and fix it
4. Mark the gate FAIL

"I found the fix and it was easy" is not a reason to apply it.
"The fix is obviously correct" is not a reason to apply it.
"The test would pass if I just changed two lines" is not a reason to apply it.
Fixing it yourself contaminates the independence of the verification pass and
is exactly what happened in the second incident above.

## Run the declared adapter steps (ADR-008 AC4)

Two of ADR-008's three adapter call sites belong to this skill's own lifecycle.
Both run through one command, whose exit code **is** the finding — `0` pass,
`1` fail, `2` blocked:

```bash
# At gate-checkout time, before a branch switch in a shared lane worktree:
python3 ~/harmonic-forge/tools/gate/run_adapter.py lease:check_owner \
    --repo <repo> --worktree <worktree> --report-only

# Immediately after the PASS/FAIL verdict, BEFORE the gate report is posted:
python3 ~/harmonic-forge/tools/gate/run_adapter.py residue_sweep \
    --repo <repo> --issue <N> --target-sha <sha>
```

Fold each result into the gate report. **A `blocked` result is reported as
BLOCKED in the report — never as a pass and never silently omitted.** A repo
that declares no adapter for a capability gets exactly that: a visible
"not declared" line, which is the whole reason the manifest is optional rather
than assumed. Do not substitute the repo's own underlying command for this
call; the point of the seam is that the gate asks the same question in every
repo and the repo answers in its own terms.

## Write scope: the three-tier model

A gate may `CREATE` new nodes and edges in the production store. **A gate may
never `DELETE`, `DETACH DELETE`, `SET`, or `REMOVE` anything it did not
create in that run** — the invariant above, and the reason for it (an
unbound-neighbour `DETACH DELETE` stripped every relationship off a live
account node graph-wide), is recorded in full in the consuming repo's own ADR,
linked from the adapter half. Every gate's write scope falls into one of three
tiers:

| Tier | Where writes go | Use |
|---|---|---|
| **R** | nowhere — read-only against live | the default; most gates belong here |
| **W** | a disposable restored copy in a separate container | anything that needs to mutate pre-existing state |
| **P** | production, HITL only, via the migration chain | migrations only — **never** gate fixtures |

**Tier R**: open a read-only session so the driver rejects a write clause
regardless of what the query text says. Prefer this for any gate that only
verifies existing state.

**Tier W**: a spec that needs to mutate pre-existing state — not merely create
new fixtures — runs against a disposable restored copy, not production. The
adapter half names the load/status/teardown commands, the container, its
offset ports, and how to point a gate at them. **A repo whose adapter declares
no Tier W availability text simply prints none** — that is an absent
capability, not a licence to write to production.

**For a browser/E2E TC that needs the actual running dev stack** (not a
test-isolated call) pointed at Tier W, use the repo's gate-restart wrapper's
tier flag, which sets the connection as real process env vars that the app's
settings loader resolves ahead of its env file — it never edits that file,
which this session is barred from touching. Requires Tier W already loaded; it
refuses with a clear message otherwise and will not load one for you. Real
incident this fixes: three browser-driven TCs reported BLOCKED with "no
sanctioned mechanism exists" before that flag existed.

**Restore before ending the gate session** — the same wrapper with no tier
flag. The lane3-end task never stops or restarts the stack by design (that is
the documented steady state between gates), so a Tier W stack stays silently
pointed at the disposable copy after this session ends. Left as is, either a
later teardown breaks the shared dev stack (health checks fail, the env file
reads correct throughout — the actual cause is not visible from anything an
operator would normally check), or a later session reuses the still-running
stack believing it is against real data. The task itself prints a loud
reminder — do not skip acting on it.

**This section used to say Tier W was "not available yet … stop and
escalate," and that sentence caused a real incident.** The harness had existed
for three weeks; a Lane 3 session facing exactly the case it was built for was
instructed, in writing, to escalate instead — and 596 fixture nodes reached
the operator's production graph. Do not reintroduce that instruction in any
form. If Tier W is genuinely broken, that is a defect to file, not a reason to
write to production.

**Tier P**: the existing migration apparatus only (dry-run default,
`--execute`, `--expect N`, self-emitted receipt). A gate spec claiming a
*fixture* needs Tier P is the signal to re-scope, not to grant it.

**What a Tier W PASS does and does not mean**: it means verified against the
operator's real data as of the last dump, with no concurrent writers. It does
**not** mean production's current state satisfies the precondition, and it
does **not** mean concurrent processes don't interfere. A gate report run
under Tier W must say so in one line — never let a Tier W PASS read the same
as a Tier R PASS.

## The one question to ask before any action

"Does this action change anything — code, config, git history, or running
state — that existed before this gate session started, and was this specific
action named in the pre-approved test spec?"

If the answer to the first part is yes and the second part is no: stop.
Report. Do not proceed.

## Any "restored"/"reverted" claim needs live re-check evidence, in the same comment

One real incident included a second failure on top of a config mutation
itself: the gate comment claimed the setting "was restored during testing" —
false, verified independently afterward by Lane 1, still enabled. A restore
claim with no evidence attached is indistinguishable, to a reader, from a
restore claim that's actually true.

This isn't specific to any one system. **Any gate report that mentions
changing something temporarily — a seeded test row, a config value, a feature
flag, anything — and claims it was cleaned up/reverted/restored, must include
the actual re-check output proving it, in the same comment, not just the
assertion.** Same discipline as a comment-posting tool's mandatory
refetch-and-diff self-check, applied to state claims instead of comment
content: don't trust your own memory of having cleaned up, show the
query/command that confirms it. If you can't produce that evidence (e.g.
you're not certain the revert step actually ran), say so explicitly —
"attempted revert, did not verify" is honest and useful; "restored" as an
unverified assertion is what caused this incident.
