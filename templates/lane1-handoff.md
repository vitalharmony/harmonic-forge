<!-- Lane 1 → Lane 2 handoff artifact. Copy this structure for every handoff. -->

## Handoff: [Issue #N — Short Title]

**Scope:** {what this handoff covers, e.g. "guard only, purge is separate"}
**Next:** {what Lane 2 does with this, e.g. `Implement H<N>` once posted}
**Threat model:** {good-faith | hostile-author: <R-0371 kind>}
**Recognizer:** {none | schema: <format> | open-text: <grammar>}
**Authoritative signal:** {structured-output | exit-status | receipt | git-object | api-field | unavailable: <reason>}
**UI change:** none

<!-- harmonic-forge#1193: `l1_post.py` requires Recognizer and Authoritative
signal on a `tooling-exception` issue; delete both lines on any other. `none`:
the design recognizes nothing. `schema:` parses a documented format with a real
parser (JSON, TOML, YAML, this repo's own receipts). `open-text:` recognizes a
grammar this repo does not own (shell text, another tool's CLI or config,
Markdown, prose, log lines), and pairs only with `unavailable: <reason>`. One
form on one line: a design with any open-text part declares `open-text:`. -->

<!-- harmonic-forge#1274: every handoff on a vitalharmony issue declares its
UI change. Keep `none` unless the work changes a repo's rendered UI (its
`frontend/ui-version.toml` `brand` paths); then say in plain words what is
replaced and what goes away, after the operator's `UI <KEY>: <reason>` plan
grant is recorded on the issue. `l1_post.py` refuses a missing line and a
declared change with no recorded plan grant; the merge-time `ui-approval`
status is the stop for a wrong `none`. -->

<!-- hrse#1703: `l1_post.py --kind handoff` refuses a post whose lead region
(everything above the first heading after this one) lacks these two labelled
lines, unfilled, or over the byte cap — keep each to one line, and keep the
placeholder braces on the SAME line as their closing brace (a wrapped
placeholder isn't detected as one; harmonic-forge#382 already found this
once for the other headings below). -->

### Threat models (R-0371; harmonic-forge#1192)

A `tooling-exception` handoff declares one. `hostile-author` only when the
change mints, relaxes or bypasses one of R-0371's authorizations
(`ae-or-ready-for-l3`, `batch-merge-grant`, `preclose-inspected-gate`,
`model-tier-gate`, `auto-ae`, `review-waiver`, `deny-hook-relaxation`), and
then the board Tier is `deep`. Everything else is `good-faith`.

| Actor | good-faith | hostile-author |
|---|---|---|
| Operator: chat typed at `UserPromptSubmit`, receipts the operator authorizes | trusted | trusted |
| Author: the session that writes the inputs this tool reads (handoff bodies, flags, receipts, branch content) | makes mistakes, does not evade the check | may craft inputs to pass the check |
| Third parties: free text in issue, PR and comment bodies written by others, fetched pages, third-party CLI stdout | untrusted data | untrusted data |

Trusted in both: checked-in code and rules at `origin/main`, structured GitHub
API fields, git objects, and receipts this repo's tools write under
`~/.claude/state/`. Good-faith never excuses injection through a parser or
subprocess; it only excludes the author evading their own guard.

### Issue
- GitHub: {url}
- Labels: {labels}
- Acceptance criteria: reference the issue body by default — Lane 2 fetches
  it directly (`gh api repos/OWNER/REPO/issues/N --jq .body`, REST — see
  harmonic-forge#220). Quote a specific line verbatim only when
  this handoff's spec depends on exact wording (e.g. disambiguating a
  criterion that reads differently than Lane 1's diagnosis) — otherwise a
  copy silently drifts if the issue is edited after handoff.

### Lane 3 Gate Variant
{standard (`rules/testing-gate.md`) | UI golden path
(`rules/frontend-ui-golden-path.md`) | project-specific skill, e.g. HRSE2's
`.claude/skills/lane3-gate/SKILL.md`} — name it explicitly so Lane 3 doesn't
have to infer which gate applies.

### Affected Files
| File | Lines | Change type |
|---|---|---|
| path/to/file.py | 45–78 | Modify — replace X with Y |
| path/to/other.py | new | Create — new service module |

### Root Cause / Entry Point
> "{quoted line or condition that is the root cause}"

<!--
Scenario Trace guidance (kept OUTSIDE the section below, which l1_post.py validates):
The issue's own example (the screen, command or input it names), walked step by
step from the user-visible entry (route, screen, command, input) to the exact code
this handoff changes. Every hop carries a `file:line` and is marked `verified-live`
with how it was verified, this session. For a command the handoff tells a lane to
run, the trace includes that command's actual output from a run by Lane 1. For a
route or URL, cite the `file:line` of its handler. `l1_post.py` refuses a trace with
no `file:line` or no `verified-live`; whether it reaches the changed code is
`pitch-inspection` check 8's. What a trace catches (harmonic-forge#920, six reworks
in one week traced to handoffs, not to Lane 2 or Lane 3):

- "Every site" from one grep form: the trace follows the example to the sites that
  form missed (LeasePAL P9: two `$${obj.field}` sites).
- A rule's effect on its own surface: the hide rule stranded the bar hidden because
  nothing walked the viewport (LeasePAL P10, first).
- Scoping a component out without checking which one the issue's own screen uses
  (LeasePAL P10, second: the renter quote uses `LpAppDock`).
- A guard added to the redirects but not to the form the same user lands on (LeasePAL
  P11).
- A command specified without running it, and a sibling file the walk would have
  shown (ke'nekted K61: `sync_rules.py --pull` versus `--project`; a missed
  `.claude/agents/.gitignore`).
-->

### Scenario Trace
{the issue's own example, hop by hop: each hop `path:line` and `verified-live` (with the command or read that verified it)}

### Design Alternatives Considered
{none | list each plausible design that was weighed and why it was rejected
in favor of the chosen one} — "none" means there was one obvious design; a
non-"none" answer is a `pitch-inspection` trigger (see
`3-lane-protocol.md` § Pre-Flight Second Read), not a formality to fill in
after the fact. If the design recognizes inputs in a grammar this repo does
not own (shell text, third-party CLI/config syntax, natural-language prose),
"none" is invalid: list the authoritative-signal alternative and why it was
rejected or unavailable.

### Load-Bearing Assumptions
{none | list each assumption about existing behavior this spec depends on,
each marked **verified-live** (checked against the actual running
code/system by *this session*, cite how — a number or state check carried
forward from an earlier report doesn't count, see `universal-lane1.md`
§ Verification standard) or **asserted** (believed true, not yet
checked)} — any assumption left **asserted** is a `pitch-inspection`
trigger. An assumption that turns out wrong invalidates everything built
on it; naming it here is what makes it checkable instead of silently
inherited.

### Consumers and Equivalents
{for each contract this handoff changes (a function, query, file format,
heading list, receipt field, CLI flag): every existing reader, and any
existing implementation of the same behavior, each with the search that
found it, e.g. `git grep -n HANDOFF_HEADINGS`.}
Then one of two labeled forms, each label on a line of its own
(harmonic-forge#1502; `l1_post.py` refuses a field with neither):
Contract: {<project>.<name>, one line per id in docs/CONTRACTS.md}
— or —
No index entry applies: {why}
Search: {the command that found no entry}
`l1_post.py` checks only the form; pitch-inspection checks the searches
(harmonic-forge#838). Load-Bearing Assumptions verifies what this handoff
states; this field finds what it forgot to state, which is where most
handoff-origin defects came from. Before adding or reimplementing a shared
behavior, consult its contract entry (`docs/CONTRACTS.md`, harmonic-forge#1501)
and search consumers; reuse or extend the owner; record any semantic
difference in Consumers and Equivalents.

### External Equivalents
{does the world already do this? every package, OSS product or hosted
service that already provides the behavior, each with its verdict}
Then one of two labeled forms, each label on a line of its own
(harmonic-forge#1693; `l1_post.py` refuses a field with neither, or both):
Candidate: {<name> — <adopt | adopt-and-extend | reject> — <why>, one line per candidate}
Search: {the public GitHub repository queries run on the web, plus package registries, OSS products and hosted services}
— or —
Not a build: {why: a fix or edit inside an existing owner; no new component,
service, library-shaped module or UI system}
Consumers and Equivalents asks whether our own code already does this; this
field asks whether anyone else's does. Search public GitHub repositories
(WebSearch limited to `github.com`, never `gh search`), the package registries (PyPI,
npm, pub.dev, crates.io as the stack calls for), the OSS products in the
category and the hosted services before designing a build. An `adopt`
candidate passed over is a pitch-inspection finding, and a build-vs-adopt
choice routes to `product-strategy` (R-0107). `l1_post.py` checks only the
form; the separator is `—` or `--`.

### Developer Docs
{each developer-doc page this change makes wrong or incomplete, with the
section to edit, one per line | no adopter-facing change} — on a
harmonic-forge issue only; delete this section on any other. Rule: R-0483
(`rules/universal-lane1.md`).

### Live Probe
{none | for each external call this handoff adds or changes (a network
fetch, an LLM or CLI call, an API or Drive write, a subprocess to an
installed tool): the exact call, run once by Lane 1 this session in a
read-only or scratch posture, with its output pasted or linked} — "none" is
valid only with the search that found no such call, e.g.
`git grep -n -E 'urlopen|subprocess|claude -p'` over the Affected Files
(harmonic-forge#994). The first run of a new external call must not be Lane
3's gate: openclaw-projects#35 took five reworks because the arXiv queries
and `claude -p … --tools ""` first ran there. `l1_post.py` checks only that
the section is filled in, and a bare "none" posts; pitch-inspection re-runs
one probe and checks the "none". When this section is present, Lane 2's completion
must pass `l2_post.py post --kind completion --real-run <file>` with the
output of one real run (or one line saying why none applies);
`l2_post.py` writes the `### Real run` heading (harmonic-forge#996/#999).

### Delegated Judgment Calls
{none | list each design decision this spec deliberately leaves to Lane 2
rather than resolving here} — "none" is the common, zero-cost answer. A
non-"none" answer is a **Plan-First trigger** (see `3-lane-protocol.md`
§ Plan-First Implementation): Lane 2 must post its resolution as a plan and
get it reviewed before writing any code. Don't write "none" here because a
decision is inconvenient to make now — an undeclared delegation is exactly
the gap that produced HRSE2 #233's recurring bug class.

### Pre-Flight Preconditions
{none | for a live/`--apply`/data-mutating command or a cross-repo
deliverable, list every precondition the receiving action will hit, each
marked **traced** (target's guard-clause/required-flag chain read, evidence
pasted inline), **verified-present** (confirmed live in the *receiving*
environment — tool installed, worktree trusted, sibling path exists), or
**external-blocked** (genuinely unresolvable by either lane, e.g. a live
console value only a human can check — name it, don't guess it)} — see
`3-lane-protocol.md` § Pre-Handoff Precondition Trace. A blank/incomplete
field on a qualifying handoff blocks posting, same as an "asserted"
Load-Bearing Assumption. Lane 2 does not trust this field on faith — it
re-verifies each item itself before implementing (same section).

### Implementation Spec
**If this handoff triggers Plan-First Implementation** (`3-lane-protocol.md`
§ Plan-First Implementation — Delegated Judgment Calls above is non-"none",
the work mutates git/live data, or HITL said `Plan-first H<N>`): **keep this
heading and mark the section withheld** — e.g. "**Withheld pending Lane 2's
plan.**" Do not delete it: an absent section is indistinguishable from a
forgotten one, to a reviewer and to `l1_post.py` alike, and a section that
states its own intent is mechanically checkable. `validate_plan_first_spec`
(hrse#980) refuses a `--plan-first true` handoff whose Implementation Spec
carries no such marker, or whose numbered steps begin above it. Post
everything above as the handoff,
stop there: Lane 2's trigger is `Plan H<N>` or `owes=plan` (not
`Implement H<N>` — see `3-lane-protocol.md` § HITL Gate Language step 2a). Once Lane 2's plan
draws a PROCEED/PROCEED WITH NAMED CHANGES verdict, post this section as a
**follow-up comment** on the same issue, incorporating any named changes,
and only then does Lane 2 implement (`Implement H<N>`, or that follow-up
comment seen on its comment watch). This is a hard split, not a
formality — per ADR-005 (HRSE2 #236), co-delivering the spec with a "plan
first" instruction in the same comment is what let the gate be skipped
even when explicitly, repeatedly stated. Otherwise (the common case, no
Plan-First trigger): {explicit step-by-step instruction for Lane 2 — no
ambiguity}

**Long-running script requirement:** if the implementation will make more
than 50 sequential network calls, or one full run may outlive a Lane 3
execution turn, this spec must require (1) incremental checkpointing plus
safe resume, (2) a bounded-work control such as `--limit N`, and (3) a
network-free report mode that reads local checkpoints/results. Include one
concrete test case for each. A terminal-only evidence artifact, progress logs,
or a longer timeout is not a substitute. See `3-lane-protocol.md`
§ Long-Running Script Handoffs.

**No secrets in this handoff.** Name the env var a step depends on, never
its value — this handoff is posted as a permanent comment on the GitHub
issue, a wider audience than a local file. **Same applies to sensitive
real-world data that isn't a credential** (negotiation figures, PII,
contact details) — see `rules/universal-agent.md` § SECURITY → "Passing
sensitive real-world data between lanes" for the gitignored-local-file +
path-only-comment pattern.

### Test Cases (for Lane 3)
The proof each level of work needs is in rules/code-standard.md.
For a Tooling Exception, list one kill check per AC-bearing mechanism:
AC → the stub patch that removes the mechanism → the test that must fail.
Keep the checks file and patches outside the tracked worktree.
1. After fixing, [action] must produce [Y] and must NOT produce [Z].
2. ...

### Read-Before-Edit Instruction
Read the cited lines and quote the root-cause line or condition before
making any change.

### Ambiguity Gate
If any instruction above is unclear, Lane 2 must stop and escalate to the
Tech Lead before making any change.
