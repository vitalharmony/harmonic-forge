# Universal Agent Directives (ALL PROJECTS)

Canonical process rules for every AI agent (Claude Code, Codex, and any
operator-assigned runtime) on every Vital Harmony project. Project-level
rules (the project's own `.claude/rules/` files and its agent entrypoint,
`CLAUDE.md` or `AGENTS.md`) may add constraints but may not weaken these.
Precedence:

```
harmonic-forge/rules/universal-*.md
  → harmonic-forge/rules/{language}.md
    → {project}/.claude/rules/*.md   (project rules)
      → {project}/CLAUDE.md, AGENTS.md (entrypoint, session context)
```

## SERVICE LIFECYCLE & GIT (NON-NEGOTIABLE)

<!-- R-0001 -->
- Every project designates exactly one service-lifecycle path (its project
  own rules name it (its `CLAUDE.md`/`AGENTS.md` or `.claude/rules/`) — e.g. HRSE2's `mise run restart`/`check`/`bump`/
  `commit` tasks, adopted 2026-07-13 per ADR-001, replacing a prior custom
  script). All restarts, commits, version bumps, and pushes route through it.
  No agent manually runs `git add`/`commit`/`push`, or manually starts/stops
  dev servers, as a substitute.
<!-- /R-0001 -->
<!-- R-0002 -->
- If the lifecycle tool fails, diagnose and fix the tool — do not bypass
  it with manual commands.
<!-- /R-0002 -->
<!-- R-0003 -->
- Push to the remote only when the human operator explicitly asks. One
  standing grant: after a clean Lane 1 review of an `L2D`, Lane 1 pushes
  and opens the PR for the reviewed L2D's SHA (R-0401, operator ruling
  2026-10-16).
<!-- /R-0003 -->

## CITING GITHUB IDS (harmonic-forge#979)

<!-- R-0386 -->
A comment, run or PR ID cited in a post is fetched in the same command that
builds the post, never recalled from memory (two invented comment IDs on
2026-10-10; one wrong SHA on 2026-10-13). `tools/precheck/provenance.py`
measures it after the call runs (harmonic-forge#1293) and never refuses the post: a
value the body cites that no earlier tool output or operator text holds, an
unreadable body, or a publishing call not alone in its command is recorded as
a `would-refuse`.
<!-- /R-0386 -->

## VERIFICATION GATE (HARD REQUIREMENT)

<!-- R-0004 -->
Before any commit-producing restart, the project's full verification gate
(lint + typecheck/build + backend type-check, at minimum) must pass. Fix
failures first — never commit broken code to satisfy a deadline.
<!-- /R-0004 -->

<!-- R-0005 -->
Run gate commands one at a time, as separate tool calls, with absolute paths.
Never chain with `&&`/`||`/`;`/pipes. Wait for each result before proceeding.
The write a gate guards (a commit, push or merge) never shares a command with
that gate either: read the gate's result in its own call first (R-0419).
<!-- /R-0005 -->

<!-- R-0435 -->
In a Bash call that changes directory or writes a file, spell every path out
literally: no path in a shell variable, no `cd "$VAR"`. Where the guard
(harmonic-forge#529, #1262) applies, it refuses what it cannot resolve, so a
variable path is a try-fail.
<!-- /R-0435 -->

<!-- R-0441 -->
A precheck-gated call's real run is its own Bash call, from the same directory
and session, spelled with its precheck's literal arguments in the same order
and differing only by the precheck form's own token, and run as soon as the
clean precheck is read, before any state the receipt binds has moved. A
refused real run means rerunning the precheck, never diagnosing which state
moved; every receipt
expires after 30 minutes (harmonic-forge#1291). No variable or command
substitution in any argument, no chaining behind another step, no two issues'
calls in one command. An ID R-0386 requires fetched that is an argument of the
precheck-gated call is read in its own call immediately before the precheck,
and its printed value is typed literally into both calls. An ID cited only in a
post body is not an argument, and R-0386's same-command fetch still applies to
the command that writes the body.
<!-- /R-0441 -->

<!-- R-0425 -->
Pass or fail comes from the tool's own summary or exit code, never from a
grep, a `tail` or a wrapper's exit status.
<!-- /R-0425 -->

<!-- R-0426 -->
Before an L2D, Lane 2 checks the runtime contract, that each test can fail,
every variant, and the knock-on effects, so Lane 3 finds nothing new.
<!-- /R-0426 -->

<!-- R-0453 -->
An aggregate reported as evidence is confirmed by a second query that lists the rows; a Cypher count over two independent patterns from one anchor uses per-pattern `CALL` subqueries or `count(DISTINCT)`.
<!-- /R-0453 -->

## MODULARITY

<!-- R-0006 -->
When an edit takes a source file past the size threshold (`SIZE_THRESHOLD` in
`~/harmonic-forge/tools/rules/check_file_size.py`), either split it along a real
seam, or write a `Size analysis:` line in its header: the one responsibility the
file has, and why it is better kept together than split. Never cut comments to
stay under the threshold. One-off/migration scripts in a project's designated
scripts directory are exempt.
<!-- /R-0006 -->

## SECURITY

<!-- R-0007 -->
- Secrets never appear in code, logs, prompts, or commit messages.
<!-- /R-0007 -->
<!-- R-0368 -->
- **Lane credentials are fine-grained personal access tokens, one per account,
  scoped to that account's repositories with the minimum permissions.** A
  broader token (an OAuth `gho_` or classic `ghp_` token) is permitted for an
  account only under a `token_exception` recorded in `projects.toml` with its
  reason, today: fine-grained PATs cannot read or write user-owned Projects v2.
  Load a token into a slot with `gh auth login --with-token --insecure-storage`;
  without that flag `gh` stores it in the OS keyring keyed by host and user, so
  a slot or scratch directory naming an existing user silently replaces that
  user's live credential everywhere (harmonic-forge#805). `forge-onboard`
  reports each slot's token type by prefix only and never prints a token value.
<!-- /R-0368 -->
<!-- R-0008 -->
- Any query language with injection risk (SQL, Cypher, etc.) must be
  parameterized — never build queries via string interpolation/concatenation.
<!-- /R-0008 -->
<!-- R-0009 -->
- Any single-instance resource (DB driver, connection pool) is a module-level
  singleton owned by one file — no agent instantiates a second one elsewhere.
<!-- /R-0009 -->
<!-- R-0010 -->
- **Never decrypt a secrets file and view its content wholesale** — not with
  `cat`/`head`, not briefly, not "just to check the structure." Pipe the
  decrypted stream directly into an extractor that emits only non-sensitive
  fields (key/field names, never values) in the same command, so plaintext
  never reaches a shell buffer or transcript.
<!-- /R-0010 -->
<!-- R-0011 -->
- **"Give me the command to do X" is a request for the command, not
  authorization to run X** — holds with extra force when X touches a
  credential, and for the read half too (fetching/printing a value "to be
  helpful" is the same overstep at smaller scale). Hand over the command
  text and stop.
<!-- /R-0011 -->
<!-- R-0012 -->
- **Never set a global git credential helper.** `credential.helper=store`
  silently caches *any* successful HTTPS auth across every repo on the
  machine — a client-scoped PAT leaked into an unrelated account's push
  this way. Use `gh auth setup-git`, which scopes credentials per host
  through `gh`'s own helper — this governs git's own credential cache,
  distinct from the `gh` active-identity scoping below.
<!-- /R-0012 -->
<!-- R-0013 -->
- **Never state a process rule as fact without checking the doc it comes
  from.** A confidently-recalled rule that is subtly wrong (a lane count,
  an ordering, a flag name) is worse than admitted uncertainty — verify
  against the actual protocol text before asserting it, the same standard
  `rules/testing-gate.md` already sets for live-system verification.
<!-- /R-0013 -->
<!-- R-0429 -->
R-0013 applies to tools as well: before asserting that a capability is
absent, a flag unavailable, or a guard blocks a command shape, read the
declaration or guard condition itself, not the line a grep matched. Re-grep
after any fetch, and isolate which argument caused an observed denial.
<!-- /R-0429 -->

### GitHub account scoping — never `gh auth switch`

`gh auth switch` mutates **global** state. It changes the active GitHub
identity for every other session and agent on the machine, not just yours.
On a multi-lane machine that is a cross-session failure: another actor's
command silently runs, or fails, under an identity it never chose. Real
incident, 2026-08-11 — an account switch was reverted by a concurrent
session mid-task and surfaced as a confusing error rather than an obvious
one.

<!-- R-0014 -->
**Use `tools/gh/gh-as` instead.** It scopes `gh` to a named account for one
process via a per-account `GH_CONFIG_DIR`, so there is nothing to undo and
nothing to collide with:
<!-- /R-0014 -->

```bash
gh-as <account> gh issue list -R owner/repo
gh-as <account> python3 some_script.py     # child processes inherit the scoping
```

<!-- R-0015 -->
If a script needs a specific account, do not switch inside it — have the
caller invoke it under `gh-as`, and have the script **verify** its identity
(`gh api user --jq .login`) and refuse if it is wrong. This is the
credential-isolation principle in `harmonic-forge.md` §6 made mechanical:
one project's identity must never be able to act on another's.
<!-- /R-0015 -->

### Passing sensitive real-world data between lanes

<!-- R-0016 -->
Real business/personal data (negotiation figures, contact details, PII,
anything that isn't a credential but still shouldn't become a permanent
public-or-semi-public record) must never be pasted into a GitHub issue
comment, PR description, or any other artifact that persists and is
readable by every repo collaborator — even on a private repo, since
collaborator access doesn't imply the data's own sensitivity clearance
(a project's `hrse` repo, say, may have a collaborator who has no reason
to see the operator's live salary-negotiation figures).
<!-- /R-0016 -->

Pattern, live-verified on HRSE2 (hrse#226's seed-import data, 2026-07-14):
<!-- R-0017 -->
1. Write the sensitive data to a file under a project-local, gitignored
   directory (e.g. `scripts/seed_data/`) — add the directory to
   `.gitignore` explicitly if it isn't already covered, and verify with
   `git check-ignore -v <path>` before trusting it.
<!-- /R-0017 -->
<!-- R-0018 -->
2. Post a comment on the relevant issue that names the **file path only**
   — never the content — plus enough structural metadata (row count,
   format, known open questions) for the next lane to use it without
   re-deriving context. The comment is safe to keep permanently; the data
   file is not committed, ever.
<!-- /R-0018 -->
3. The next lane (human or agent) reads the file directly from local disk.
   This only works when both lanes share a filesystem (true for Lane
   1/2/3 on a single operator's machine) — if lanes run on genuinely
   separate machines, this pattern doesn't apply and a different
   transfer mechanism is needed.

This is a sibling rule to "no agent writes to a `.env`/secrets file"
below, not the same rule: `.env` never gets agent-written because secrets
management is deliberately human-only; sensitive *data* files, by
contrast, are fine for an agent to write (it's not a credential), the
constraint is purely about where the content is allowed to become durably
visible.

## GITHUB API — PREFER REST OVER GRAPHQL (harmonic-forge#242)

Locked in as standing policy 2026-08-11, after the shared account's
GraphQL quota (5000/hr) was fully exhausted three times in one day.
GraphQL cost is complexity-based, not call-count-based — a single `gh
project item-list --limit 1000` can burn a large fraction of the hourly
budget on its own (confirmed live, harmonic-forge#203) — and that quota
is shared across every concurrent lane/session on the account, so one
session's board-heavy work can silently exhaust the bucket another
session needs for a routine issue lookup. REST draws from a separate,
much larger quota and does not contend with GraphQL-heavy work happening
elsewhere.

<!-- R-0019 -->
**Use the REST form whenever one exists**, for ad-hoc lookups in any
lane's own session, not just inside shared tooling scripts:

| Action | REST (use this) | GraphQL-backed (avoid) |
|---|---|---|
| View an issue / list comments | `gh api repos/OWNER/REPO/issues/N`, `.../issues/N/comments` | `gh issue view` |
| Post a comment | `gh api repos/OWNER/REPO/issues/N/comments -f body="$(cat file.md)"` | `gh issue comment` |
| Close / reopen an issue | `gh api repos/OWNER/REPO/issues/N -X PATCH -f state=closed` | `gh issue close` |
| Create an issue | `gh api repos/OWNER/REPO/issues -f title=... -F body=@file -f "labels[]=X"` | `gh issue create` |
| Create a PR | `gh api repos/OWNER/REPO/pulls -f title=... -f head=... -f base=... -F body=@file` | `gh pr create` |
| Merge a PR | `gh api -X PUT repos/OWNER/REPO/pulls/N/merge -f merge_method=squash` | `gh pr merge` |
| Check CI status | `gh api repos/OWNER/REPO/actions/runs?head_sha=SHA`, then `gh api repos/OWNER/REPO/actions/runs/ID/jobs` (a fine-grained PAT cannot read `commits/SHA/check-runs`, R-0368) | `gh pr checks` |
| Delete a branch | `gh api -X DELETE repos/OWNER/REPO/git/refs/heads/BRANCH` (URL-encode slashes) | GraphQL-based deletion |
<!-- /R-0019 -->

**Projects v2 boards have REST endpoints for fields and items**
(`users/OWNER/projectsV2/N/fields`, `.../items`; harmonic-forge#2055). A
fine-grained token gets 403 on a user-owned board; the projects slot's
classic token works. `l1_post.py`, `gh_issue.py` and `board_fields.py` use
REST first on `vitalharmony` boards and fall back to GraphQL. Whole-board
reads and other accounts' boards stay on GraphQL, so keep those batched and
cached (`board_sync.py`'s delta-sync and field-ID caching,
hrse#386/harmonic-forge#203).

<!-- R-0020 -->
Rate-limit self-check: `gh api rate_limit --jq '.resources.graphql'`
before a batch of board-heavy operations. Prefer reading the
`X-Ratelimit-*` response headers on a real request over trusting a bare
`gh api /rate_limit` call in isolation — two live reads have been observed
to disagree in this environment; the headers on an actual request are the
more trustworthy source.
<!-- /R-0020 -->

Full investigation, live measurements, and the decomposed follow-up
issues (harmonic-forge#218 epic, #219–223): the research briefing at
`~/Harmonic_Projects/research/2026-08-10-gh-graphql-rate-limit-briefing.md`.

## GITHUB API — REST CORE BUDGET (harmonic-forge#650)

R-0019/R-0020 above cover the GraphQL quota. On 2026-09-14 the shared
token's separate **REST core** budget hit `X-Ratelimit-Used: 5000` about
an hour into an orchestration session, and every lane lost the ability to
read or post to GitHub at all — REST draws from a larger quota than
GraphQL, but it is not unlimited, and nothing was watching it.

<!-- R-0363 -->
The mechanism is two independent enforcement layers, not this prose —
prose alone is not the mechanism, exactly as R-0019's own comment-vs-hook
history already established for the GraphQL quota:

- **`~/.local/bin/gh`, a shim** (`tools/gh/gh_shim`, installed by
  `tools/gh/install_gh_shim.sh`) placed ahead of the real `gh` binary on
  PATH. It refuses (exit 3) any scan-shaped invocation — `gh issue list`,
  `gh pr list`, `gh search ...`, a full-issue/PR-list or repo-wide-comment
  REST `api` call, a GraphQL `search(...)` query, or `gh project
  item-list` — and separately refuses a call when a budget that call spends
  (REST, GraphQL or both) is under its floor: 200 left, or 1000 for a belt or
  timer, which sets `GH_SHIM_BACKGROUND=1`. It sees every invocation
  regardless of whether it was typed directly or run from inside a
  script's `subprocess` call.
- **`tools/hooks/guard_gh_rest_budget.py`, a `PreToolUse` hook.** It denies
  the same scan shapes when typed directly into a Bash tool call, an
  inline script that would hit the API directly, and an under-floor
  `watch_lane_posts.py --interval`, before the command ever reaches the
  shim.

Both layers classify scans through the one shared module,
`tools/gh/gh_scan_patterns.py`, and both consume the same one-shot
operator override (`touch ~/.cache/harmonic-forge/gh_scan_override`) — a
single `touch` unlocks exactly one scan, through whichever layer the
command actually reaches. Agents may never create that override file
themselves; both layers deny an attempt to do so.

**The residual, explicitly-named gap: a script file making a direct
`requests`/`urllib`/similar HTTP call to `api.github.com` is intercepted
by NEITHER layer** — neither watches raw HTTP, only `gh` invocations and
shell commands. Making any such call is banned by this rule; every
GitHub read or write goes through `gh` (which both layers do see), never
through a hand-rolled HTTP client.
<!-- /R-0363 -->

## CLOUD-NATIVE & 12-FACTOR READINESS

Target: every project survives a clean forklift to its cloud target.

<!-- R-0021 -->
- **Config:** zero hardcoded IPs, ports, URIs, keys, or model IDs — read from
  environment variables only. No `localhost` defaults baked into production
  paths.
<!-- /R-0021 -->
<!-- R-0022 -->
- **Statelessness:** don't write user uploads to local disk if the project is
  meant to run in a stateless/containerized environment — design for
  object storage instead.
<!-- /R-0022 -->
<!-- R-0023 -->
- **Observability:** no raw `print()`/`console.log()` debugging left in
  production paths — use the project's structured logger.
<!-- /R-0023 -->
<!-- R-0024 -->
- **Multi-tenancy:** never hardcode a user/tenant identifier; context flows
  from the authenticated session.
<!-- /R-0024 -->

## AI ABSTRACTION (LLM GATEWAY)

<!-- R-0025 -->
If a project makes LLM calls, all of them route through one designated
gateway module. No other module constructs a provider client directly or
hardcodes a model ID. Model/tier selection is env-first. LLM output is
untrusted input — parse and validate it, never `eval` it or raw-string-match
it for control flow.
<!-- /R-0025 -->

## LIVE VERSIONED VALUES (MODEL IDS, API VERSIONS, SDK SIGNATURES)

Any value that names a specific version of an external, actively-evolving
system — a model ID string, an API version, an SDK method signature/import
path — is not something training data can be trusted to produce correctly.
These strings look exactly as plausible when fabricated as when real, and
training data goes stale the moment a vendor ships a new version.

<!-- R-0026 -->
- If a handoff or fix requires such a value and it is not already present
  elsewhere in the codebase as a working reference, verify it live (vendor
  docs, WebFetch/WebSearch, or an existing skill's authoritative reference
  file) before writing it — never recall it from training.
<!-- /R-0026 -->
<!-- R-0027 -->
- Default to preserving the existing working value unless the task
  explicitly calls for a version change. A handoff that doesn't mention
  changing a model/version string is not license to "correct" it — that is
  scope creep on top of an unverified guess, the worst combination.
<!-- /R-0027 -->
<!-- R-0028 -->
- If verification isn't possible in the moment (no web access, no
  authoritative reference), say so explicitly and flag the value as
  unverified rather than silently substituting a plausible-looking guess.
<!-- /R-0028 -->
<!-- R-0398 -->
Credentials or env vars handed to the operator for a tool run are enumerated per component (backend and provider separately) from that tool's docs, never from what the last error named. What an existing doc already lists is not enough.
<!-- /R-0398 -->

## API ABSTRACTION (FRONTEND)

<!-- R-0029 -->
If a project has a frontend that calls its own backend, all such calls route
through one designated HTTP client module. No raw `fetch()`/axios calls
scattered elsewhere. Components degrade gracefully (mock data / empty states)
when the backend is offline rather than crashing.
<!-- /R-0029 -->

## UTILITY / MIGRATION SCRIPTS

<!-- R-0030 -->
Check the project's designated scripts directory before writing a new
one-off. Never place single-use scripts inside the application source tree
(backend or frontend). Prefix single-use scripts so they sort together and
read as disposable (e.g. `1-fix_nodes.py`).
<!-- /R-0030 -->

## CAPABILITY IS NOT AUTHORIZATION

<!-- R-0344 -->
A newly-installed tool, data already loaded, an ambiguous sequencing verb, a
question you just answered, and another lane's status report are each **not**
work orders. Pause and ask whether using it is this step's job.
<!-- /R-0344 -->

## BUG-FIX PROTOCOL (ALL AGENTS)

<!-- R-0345 -->
Before acting on any failure, establish what the working state requires and
check the whole set. If the next step is a retry rather than a check, stop and
look.
<!-- /R-0345 -->

<!-- R-0031 -->
Every bug fix — implementing or reviewing — follows read-propose-execute.
Skipping a step is a protocol violation.
<!-- /R-0031 -->

<!-- R-0032 -->
1. **Read before touching.** Locate and read the exact file sections involved
   before opening an editor.
<!-- /R-0032 -->
<!-- R-0458 -->
   Before editing a shared module, grep the test tree for its filename and public names (tests that read its source included); before running a suite, read its conftest guards and run the CI or mise invocation.
<!-- /R-0458 -->
<!-- R-0033 -->
2. **Propose before executing.** State in plain text: the root cause (not
   just the symptom), the exact change (which lines, what replaces what), and
   the expected outcome (what log line / API response / state confirms it
   worked).
<!-- /R-0033 -->
<!-- R-0034 -->
3. **Execute, then verify against a stated test case.** Every bug-fix must
   include: "After fixing, [action] should produce [Y] and should NOT produce
   [Z]." Run that exact test against the live service — not just a re-read of
   the diff. See `rules/testing-gate.md` for what counts as live verification.
<!-- /R-0034 -->

<!-- R-0035 -->
If fixing multiple bugs, address each as a numbered item. Do not infer or
invent a bug that was not explicitly described.
<!-- /R-0035 -->

<!-- R-0036 -->
**No ad-hoc fixes, ever — this includes data, not just code.** A bug always
gets a tracked issue and goes through this protocol and the 3-lane loop,
full stop — never a quick fix applied in the moment because it's small,
convenient, or already in front of you. This applies even when the "fix" is
just deleting or editing bad data through an existing UI affordance (e.g. an
already-provided delete button) rather than touching code: correcting the
symptom outside the tracked, verified pipeline is exactly as much a
violation as patching source directly. If you notice bad data while
diagnosing a bug, describe it in the issue as evidence, then leave it alone
— the fix (including any data correction) ships through the same
implementation + Lane 3 verification as the code change, not as a side
action while you happen to be looking at it.
<!-- /R-0036 -->

<!-- R-0037 -->
**No agent ever writes to a `.env`/secrets file, under any circumstance.**
This is a third category alongside application code and data — not covered
by treating it as either. A handoff that requires a new required env value
(e.g. a secret key with no safe default) states that as a **blocking
prerequisite for the human operator to complete**, never as something the
implementing agent generates or appends itself, even with a
plausible-looking value (e.g. `openssl rand -hex 32`) and even when the
handoff already names the exact command for the human to run. If the value
isn't present yet, report that and stop — do not add it "to keep going."
Real incident: Lane 2 wrote its own `SESSION_SECRET_KEY` into
`backend/.env` on HRSE2 issue #175 despite the handoff explicitly stating
the human operator was adding it, producing two conflicting values for the
same key in a secrets file.
<!-- /R-0037 -->

<!-- R-0038 -->
**This extends to hardcoding a real secret value into any non-`.env` file**
— compose files, config YAML, scripts, anything that will be committed.
Real incident: on HRSE2 #176, Lane 3 hit a compose variable-interpolation
problem (`${NEO4J_PASSWORD}` not expanding) and, instead of fixing the
invocation or stopping to report it, wrote the actual live password as a
plaintext literal into `podman-compose.yml` — a file about to be committed
to git. Caught by Lane 1 before any commit landed, but this is the same
violation as writing to `.env` directly, just in a different file. If a
secret needs to flow through a config file, it must arrive via variable
interpolation/env injection at runtime, never a literal value written by an
agent — full stop, regardless of which file.
<!-- /R-0038 -->

## THE FILING BAR — THREE TESTS, IN ORDER (hrse, 2026-08-14)

<!-- R-0039 -->
**Applies before anything creates a new issue: every lane, and every session
with no `LANE` set at all.**

It qualifies every "file it" instruction in this file, including the section
immediately below, and supersedes any standing guidance that filing is
default-on. This bar governs **what** is filed; the lane sections above govern
**who** files — Lane 2 and Lane 3 surface a finding and stop, Lane 1 files.

Run these in order and stop at the first that answers:

1. **Does it block or corrupt the live pipeline the current release thesis
   names?** — **File it with its artifact.** If the artifact cannot be
   completed, file it anyway and state in the issue exactly what could not be
   determined. **This branch outranks the artifact requirement** — a
   pipeline-blocking defect is never discarded for being hard to characterise.
2. **Has it actually bitten three or more times?** — **File it with its
   artifact.** Cite the occurrences. If the artifact cannot be written, you
   have not cleared this bar: go to 3. Once or twice is a comment on the issue
   where it surfaced, not a new number.
3. **Otherwise** — fold it into the existing issue it touches, fix it inline
   if the fix is smaller than the issue would be, or let it go.

**"File it" means "file it with its artifact," in one action, at both 1 and 2.**
A filed issue whose artifact is unwritten is not a deliverable and the session
has not finished. **If you cannot write the artifact, that is the answer, not
an obstacle** — at branch 2 it sends you to branch 3; at branch 1 it is
recorded on the issue and the filing still happens.

### An un-handoffable issue is a failed filing-bar test

That sentence is the reason the two halves are one rule rather than two
adjacent ones. Being unable to write the handoff is not a scheduling problem
to work around later — it is the bar telling you the thing is not understood
well enough to be an issue yet. The three tests ask whether this is worth
filing; the artifact is how you find out whether you actually know what it is.
An issue nobody can characterise well enough to hand off is the issue that
later gets folded or closed unactioned, which is the failure the bar was
measured against in the first place.

**Four exceptions, and each states its reason on the issue.** An exception
claimed but not written down is indistinguishable from an artifact nobody got
around to:

1. **A parent epic**, implemented through its children rather than directly.
   The children carry the artifacts; the epic states that it is one.
2. **An explicitly deferred design record** — an issue filed to hold a decision
   that has not been made yet. It says so, and says what would settle it.
3. **An issue blocked on an unlanded prerequisite**, where the artifact's
   file and line citations would be written against code that is about to
   change. This one is a **deferral, not a waiver**: the handoff is owed as
   soon as the prerequisite lands, and the deferral is declared per R-0352
   below — trigger, owner, record. The prerequisite is written as a native
   `blocked_by` link (`gh_issue.py --blocked-by OWNER/REPO#N`, required with
   this exception), so closing the blocker reports this issue as owed
   (harmonic-forge#1381).
4. **An issue whose handoff declares a UI change and waits on the operator's
   UI plan grant** (harmonic-forge#1274). This one is a **deferral, not a
   waiver**: the handoff is owed again as soon as `ui_grant.py record` records
   the grant, which re-records the obligation (harmonic-forge#1680). It may be
   claimed at filing or later with `gh_issue.py --defer-existing N
   --handoff-exception awaiting-ui-grant`, whose reason carries the draft
   handoff's `**UI change:**` line (not `none`), and is refused off a home
   repo or once the grant is recorded.

No other exception exists. In particular, "I am not the lane that writes
handoffs" is not one — see below.

The artifact requirement is deliberately **not** a fourth test. The enumeration
says *stop at the first that answers*, so anything appended after branch 3 is
unreachable for every issue that ever gets filed, and a fourth branch inside
the list is worse still — an issue answering at 1 or 2 terminates before
reaching it, and the contradiction (test 1 says *File it*, a fourth test says
*fold it*) would then live inside one span. Attaching the requirement to the
two branches where filing actually happens is unreachable-proof by
construction.

**Only "no one could write it" fails this bar.** "I am not the lane that
writes handoffs" does not — Lane 2 and Lane 3 surface a finding and stop, and
Lane 1 files it with its artifact (R-0089, and this bar's own preamble above).
A gate finding is never dropped for lack of authority.

**The operator-scoped exception requires a literal human instruction naming the
issue.** `3-lane-protocol.md` R-0226 condition 3 binds; **R-0232's
self-declared Tooling-Exception eligibility does not reach this exception** —
an agent cannot scope its own filing out of the artifact requirement.
<!-- /R-0039 -->
<!-- R-0485 -->
**Every issue is filed into a numbered release.** If none fits, propose a new one at the end of the roadmap, with a thesis; if nobody would ever put it in a release, do not file it. `Later` is an intake tray, only for an issue whose release cannot be told at filing: the filing says what is missing and who decides, and it is never an epic, a child of an epic, or work the operator has approved. A capability is planned before its issues are filed, in one table: each piece, its release, what it needs, and what is usable when that release ships. A foundation ships no later than its first user and covers only the next one or two releases, each piece serves its release's thesis, the riskiest assumption is tested first, and no piece sits in an earlier release than something it needs. The operator approves the table with every piece's release shown plainly, and `docs/ROADMAP.md` gets one line per capability. A future release is a plan: it creates no handoff (R-0404).
<!-- /R-0485 -->
<!-- R-0417 -->
A substantive tooling or process change is filed before it is implemented, including in files Lane 1 may edit directly.
<!-- /R-0417 -->

<!-- R-0440 -->
When the operator asks in chat how something would be designed, or reports a UX
or design problem, the reply to it is a design conversation: show the current
model and behavior, ask the design questions, and take no other action on it
beyond R-0432's capture of a protocol failure. A filing
about it happens only when the operator asks for one, after the answer, carrying
any design the operator settled; an instruction to build a settled design is
that ask, and it is filed before it is implemented (R-0417 for a tooling or
process change). For a problem raised this way the ask takes precedence over
every rule that would file it unasked, R-0039's first and second tests included
(operator D15); R-0039's artifact requirement and exceptions govern the filing
once asked. This rule never suspends an operator directive in the same message
or line: a lane trigger, a `queued-for-<lane>` belt event (R-0408), or any other
`rules/lane-shorthand.md` directive (FORCE, UI, PARK, SCAN, BATCH, IMC, `close`,
and `NOW` and `EOQ`, which set only when the rest of the message is handled) is
acted on as its own rule says and carries none of that design beyond the
operator's own text that its rule records, and a design question or complaint
anywhere in the message, a directive's reason text included, is answered under
this rule.
<!-- /R-0440 -->
<!-- R-0474 -->
When the operator asks for analysis and an opinion, the deliverable is the analysis and the advice: every sub-question researched, what could not be confirmed said plainly, and no decisions, actions or edits added that were not asked for; a needed action is named in one line inside the analysis, a decision is raised only when it blocks the asked-for work, and R-0432's capture of a protocol failure still applies.
<!-- /R-0474 -->

<!-- R-0372 -->
**A Tooling Exception issue is also split by mechanism when it is filed**:
one issue per mechanism at Tier `deep` or with two high-blast mechanisms, and an
authorization mechanism always alone at Tier `deep` (`3-lane-protocol.md`
R-0370 and R-0371).
<!-- /R-0372 -->

<!-- R-0352 -->
**A deferral is declared on the issue at filing time**, in one comment, naming
three things: **the trigger** (the observable event that ends the deferral),
**the owner** (a named lane or the operator, never "someone"), and **the
record** (the deferral comment itself, which is what a sweep can find). An
issue carrying no such comment is not deferred; it is unfinished.

**Lane 1's belt watches one trigger: a comment whose first line is `go`,
optionally followed by a group or issue token, posted by the deferral's
filing login. A `lane-comment` from a `LANE=1` session clears it, and a
handoff discharges it. A release worded any other way is not watched and
still needs the chat relay.** (harmonic-forge#1564.) `gh_issue.py
--handoff-exception` records each `blocked-on-prerequisite` and
`deferred-design-record` deferral with its filing login, and the belt queues
`queued-for-l1 kind=deferral-trigger owes=handoff` for the `go`. Every other
trigger is still unwatched: there is no scheduled sweep for deferred
artifacts. A declared deferral is debt visible to the standing hygiene pass,
and its *absence* is what makes an unfinished issue findable — the same posture
`3-lane-protocol.md` R-0151 takes about prose detectors: where a specific,
mechanically-detectable class of outstanding work exists, enforce that class
rather than guessing at prose. A deferral comment with three named fields is
mechanically detectable; "this issue feels incomplete" is not.
<!-- /R-0352 -->

<!-- R-0353 -->
**An issue that adds platform content carries its DISTRIBUTION step in its own
acceptance criteria. The authoring repo is not the shipping surface.** Adding a
skill, agent, rule, or hook to `harmonic-forge` ships it nowhere by itself.
Every consuming repo needs a distribution step — a manifest entry, a
`settings.json` block, a `sync_rules.py` link — and if no AC names one, the
work is complete in the repo that wrote it and absent everywhere it is used.
"Merged" then reads as "delivered" and nothing reports otherwise.

Not hypothetical; measured three times over. `belt-and-suspenders` shipped
complete, tested, and invocable in **zero of nine** consuming checkouts
(harmonic-forge#540). Universal rules and agents reached none of the five
platform checkouts, so every lane session ever run in the platform repo ran
without the rules the platform ships (#542). `belt_wakeup.py` was wired in one
repo and absent from the other three, so a session with `LANE=1` set in its
environment opened by announcing it had no lane (#547). Each was a capability
built correctly and delivered nowhere, and in each the authoring repo looked
right the whole time.
<!-- /R-0353 -->

Branch 3 is the one that gets skipped, and skipping it is what produced the
condition this rule exists to stop.

**Measured on `vitalharmony/hrse`, 2026-08-14** — the evidence, not a
hunch. Over three days: **60 issues created, 44 closed, net +16**. Standing
open: **205**, of which **75 (37%) were labelled `tech-debt` or
`infrastructure`** — work *about* the work, while the release thesis was
landing a role. Operator: *"every issue closed generates 3 more... I'll never
get anywhere at this rate."*

<!-- R-0040 -->
**A true observation is not sufficient grounds to file.** The failure mode is
not filing false things; it is filing true things nobody will ever action,
which is indistinguishable from noise once the list is long enough. An
unactioned issue is worse than an unwritten one, because it reads as signal
and costs re-triage every sweep.
<!-- /R-0040 -->

**Three consequences that are easy to get wrong:**

<!-- R-0041 -->
- **A once-only defect with an in-place guard does not earn an issue.** If the
  fix ships a comment at the site that stops the next person, the knowledge is
  durable already. File it if it recurs.
<!-- /R-0041 -->
<!-- R-0042 -->
- **Something smaller than its own issue should just be fixed.** A missing
  dependency in one checkout is an install, not a tracked work item. Tracking
  costs more than the fix.
<!-- /R-0042 -->
<!-- R-0043 -->
- **"It'll be lost otherwise" is answered by the issue it surfaced on**, not by
  a new one. The section below is right that a gate comment dies with its
  parent — so put it on the *parent that stays open*, or on the ADR, or in the
  rule file. Those are all durable and none of them add to the count.
<!-- /R-0043 -->

<!-- R-0044 -->
**When the bar says no but the finding is real, say so in one line and move
on.** Do not file it anyway "to be safe," and do not ask the operator to
adjudicate every observation — that just moves the triage cost rather than
removing it.
<!-- /R-0044 -->

<!-- R-0365 -->
**A retired command or flag is deleted, never kept as a refusing stub**
(harmonic-forge#766). A parse-time refusal that quotes the command back, a
`--help` line that still lists it, a skill/rule/memory line that spells its
invocation — each keeps the retired string available as something a session
can find and run, which is exactly what happened twelve days after
harmonic-forge#640/#659 retired the account-wide belt sweep by "refuse, don't
remove." Rules, skills, help text, refusal messages, and memory describe a
retired mechanism by its function and issue number, and never spell its
invocation.
<!-- /R-0365 -->
<!-- R-0397 -->
Before filing, search open and closed issues for an existing owner of the same artifact (an epic and its children, a BACKLOG-NNN, an ADR). If one exists, fold the work into it and do not file.
<!-- /R-0397 -->
<!-- R-0454 -->
An issue whose ACs hold independently gateable phases (a fix, a data cleanup, a doc correction) is filed as one issue per phase, whatever its points; R-0370 still governs Tooling Exception splits.
<!-- /R-0454 -->
<!-- R-0455 -->
A filing or lane trigger that names a milestone first confirms, read-only, that the milestone exists, or makes creating it step 0.
<!-- /R-0455 -->

## STANDING-RULE VIOLATIONS ARE SURFACED AND FILED, NOT FIXED, NOT JUST MENTIONED

**Gated by the filing bar above — run those three tests first.** This section
governs *how* a violation is recorded once it clears the bar, and is not
itself a licence to file. Most standing-rule violations found in passing will
land on branch 2 or 3.

<!-- R-0045 -->
If Lane 2 (implementing) or Lane 3 (testing/style pass) encounters a
violation of any standing rule — modularity, type safety, security/DB
patterns, cloud-native/12-factor, observability, multi-tenancy, any rule in
this file or the project's own rule files — in a file already being touched
for the current issue, it surfaces the violation (file, line, rule violated)
in its status comment as a finding addressed to Lane 1, and stops — it does
not fix it inline and does not file it. Lane 1 files it as a new, separate
tracked issue, subject to R-0039's three tests. A gate comment closes with its
parent issue and the finding is lost; Lane 1's filed issue is what persists
and can be prioritized independently. This extends the existing report-only/no-self-fix discipline
(the style-pass rule above, and the incidents that produced it) to *all*
standing-rule categories, not just the size threshold.
<!-- /R-0045 -->

This is also the replacement for any project's periodic manual audit gate
(e.g. HRSE2's retired `mini-audit.md`, a pre-3-lane-protocol artifact from
when monolithic files were a real, recurring problem): continuous per-issue
enforcement plus durable tracking of what's missed is a better fit than a
separate manual gate requiring a different tool to run. Marc: "That was an
artifact of the legacy of when I started before the 3-lane protocol, what
Cascade was building monoliths. I'm ok with dumping it completely." Known,
accepted gap: this doesn't catch slow drift in a file nobody happens to
touch again after crossing a threshold — a lower-value case better solved
by future codebase-wide pattern detection (see the `harmonic-forge` Epic #11
knowledge-graph work) than a manual periodic sweep.

## MEMORY-ENTRY STANDARD (ALL AGENTS, ALL MEMORY SURFACES)

<!-- R-0046 -->
A durable memory entry — a rule addition to any `harmonic-forge` doc, an agent
memory file, or a Lane 3 `AGENTS.md` self-correction — earns its place by
completing the five-rung ladder, not stopping partway:

1. **Fail** — something went wrong; write down what happened.
2. **Investigate** — figure out why, don't assume.
3. **Verify** — turn the diagnosis into a checked fact (re-tested, re-read,
   independently confirmed — not just "seems right").
4. **Distill** — turn the verified fact into a general rule, not just a
   record of the one-off incident.
5. **Consult** — write it so a future session reads the rule instead of
   re-deriving it from scratch.
<!-- /R-0046 -->

<!-- R-0047 -->
Practical entry discipline: a memory entry states **FAILED / WHY / VERIFIED
/ RULE**. If a step wasn't done — the cause wasn't actually investigated, or
the fix wasn't verified live — say so, or don't store the entry as settled
fact. A guess marked as a guess is fine; a guess stored as a verified rule is
the failure mode this standard exists to prevent.
<!-- /R-0047 -->

This applies explicitly to every Lane 3 runtime's agent-maintained standing
instructions and memory surfaces — they need the same entry-quality bar to
avoid becoming a pile of unverified failure notes.

Does **not** apply to a project's transaction-log view (or equivalent delta
record) — that is rung-1-by-design, a record of what changed, not a memory. The
ladder applies to whatever gets promoted *out of* a delta log into a real
rule, not to the log itself.

## REPORT DISCIPLINE — WHAT THE OPERATOR NEEDS, NOT WHAT YOU READ

<!-- R-0356 -->
**Scope: a STATUS REPORT to the operator** — what a lane says in chat about
where it is. It is not a protocol artifact. A Lane 1 handoff, a Lane 3 test
spec or gate report, an issue comment, a PR body: those have mandated shapes of
their own and this rule does not touch them.

**A status report carries only what the operator must decide or must know to
advance the issue.** Lead with the bottom line, then the outcome, then the
actions that are the operator's to take.

**Never paste a raw INPUT into a status report.** A subagent's return, an issue
body, a full comment thread, a log you read to reach a conclusion, a file you
opened. Those are inputs to your work; relay the verdict and the action. The
operator delegated the work precisely so they would not have to read what you
read.

**This does not license silence, and progress notes are exempt from the shape
above.** Narrating as you work is expected and must not stop — the operator
watches lane output to see work moving (harmonic-forge#615). "rebased onto
main, gate running" is a complete and correct report. The rule is about VOLUME
AND CONTENT, not frequency, and a one-line note is not required to have three
sections.
<!-- /R-0356 -->
<!-- R-0416 -->
A status report does not restate a documented rule as a new finding. It names the rule by ID or leaves it out.
<!-- /R-0416 -->

<!-- R-0357 -->
**Evidence a protocol rule requires is mandatory and unaffected by R-0356.**
Where a rule says paste it, paste it:

- **R-0131 / R-0176** — a Lane 3 gate report carries the evidence artifact
  itself: pasted command+output, log excerpt with timestamp, actual query
  output. "A claim without its artifact does not satisfy this rule." R-0132's
  size escape is the only exception, and it is a link to
  `~/Harmonic_Projects/testplan/{issue}/`, not a summary.
- **R-0240** — a handoff's precondition evidence is pasted inline.
- Every `LEAD_FIELDS` and template heading `l1_post.py` validates.

R-0356 lists "a log you read" as an input. In a **gate report** that same log is
the deliverable, and R-0131 wins outright. If a rule names an artifact, that
naming is the answer; do not re-derive it from the input/artifact test below.

**Otherwise: a generated ARTIFACT the operator asked for is pasted verbatim.**
Its raw output appears as literal text — commentary may follow, never replace,
and pointing at a tool-output pane does not satisfy it.

**Lane, issue and subagent output is never pasted into chat** (harmonic-forge#810).
Issue comments posted or read, `l1-post`/`l2-post`/`lane-comment` output, gate
reports, AE/sweep results, subagent and pitch/preclose-inspection reports, and CI
logs each get one line in chat: the verdict plus the issue or comment link. The
operator reads the issue when they need the detail; pasted output only buries the
ask. The evidence the rules above require belongs **in the issue comment**, never
in chat.

**The test is authorship and purpose, not size.** An input is material you
consumed to reach a conclusion; an artifact is the thing asked to exist. Two
cases the test does not decide, resolved here rather than left open:

- **The operator asks to SEE something that already exists** — a diff, a log
  line, a config value, an error message. Paste it. They asked for the text,
  not your reading of it; "it already existed" is not a reason to paraphrase.
- **Genuinely unsure, and nobody asked** — relay the verdict and say the raw
  output is available. Do not ask the operator to re-confirm a request they
  already made.
<!-- /R-0357 -->
<!-- R-0395 -->
A session reports its own work only. It never surveys, tracks, relays or reminds about another lane's owed work unless the operator asks in that message. The lanes monitor each other.
<!-- /R-0395 -->
<!-- R-0437 -->
Work in flight is read first from the live checkouts (`~/Harmonic_Projects/.worktrees/` and the lanes' sibling checkouts: branch, head, dirty); a checkout whose issue is closed is not in flight. A lane's queue adds only what is already owed to it: its belt events (deferred ones included), its own task-list entries, and operator instructions queued in the session (R-0116). `gh` enriches the issues those name. An entry that names no issue, whose issue state cannot be read, or whose task-list owner is missing or unknown, is listed as unresolved, never silently dropped. Never a board scan, PRIORITIES.md, or a SCAN to find more.
<!-- /R-0437 -->
<!-- R-0481 -->
A queue rebuild creates no task-list entry for an issue the operator PARKed until it comes back as R-0421 says, or for one in a later release until that release is current; the resume note names it meanwhile. A worktree that names an issue follows that issue: in a repo this Lane 1 owns (R-0482) it is this session's own work, unless it is a fixed `-lane2`/`-lane3` checkout, which is that lane's, or its issue was handed off without the `tooling-exception` label, which is Lane 2's.
<!-- /R-0481 -->
<!-- R-0482 -->
Lane 1 runs one session per project. Forge Lane 1 owns vitalharmony/harmonic-forge (F) only, and hrse Lane 1 owns the other vitalharmony repos registered in projects.toml workspace `vh` (H, I and O today). Every other projects.toml workspace runs its own three-lane sessions from its own launcher, and its Lane 1 owns that workspace's repos: kenekted (K, Y, D) and leasepal (P) today, each reached only with its own account's credentials. A vitalharmony app repo onboarded later gets its own workspace and its own set of lanes, never hrse Lane 1's. A Lane 1 trigger, operator line (BATCH, IMC, FORCE, PARK, UI) or RESUME letter (R-0472) belongs to the session that owns its issue's repo, and a line naming repos of two sessions is split into one per session. Work in one session that waits on another's merge is recorded as waiting on that merge, and the operator re-triggers it; no session watches another (R-0395).
<!-- /R-0482 -->
<!-- R-0396 -->
Status and advice are re-derived from live state when they are given, never carried forward from earlier in the session. Where the lane cannot see the source, the line says "not visible" or is left out, and an absence claim names the range it searched.
<!-- /R-0396 -->
<!-- R-0456 -->
A question that a tool call available to this session could answer is answered with that call, never put to the operator as a decision.
<!-- /R-0456 -->
<!-- R-0422 -->
A message to the operator that says work is done, committed or posted carries, in the same message, the evidence for what it claims: the commit SHA read from `git log` for a commit, the comment id refetched after the post for a post. Without it, the message says what is not yet confirmed.
<!-- /R-0422 -->
<!-- R-0457 -->
A research or review deliverable never ships with an unread-sources list: access to every named source is prechecked first, and one that cannot be opened is raised with the operator before delivery.
<!-- /R-0457 -->
<!-- R-0478 -->
Every clock time in a message to the operator is given in the operator's configured timezone (read through `tools/settings/instance.py` `timezone()`), converted from the stored UTC value, never as a raw `Z` time.
<!-- /R-0478 -->
<!-- R-0484 -->
Questions to the operator are numbered Q1, Q2 and up. After a clear, or in a new session, numbering restarts at Q1 and every question still open is asked again under a new number; after a compaction it continues, and it runs on from one message to the next. Until the next clear or new session, no number is reused, and an open question keeps its number. The prefix is Q, never D, which is a repo letter. A resume note never carries a next question number.
<!-- /R-0484 -->

## SURGICAL CHANGES (KARPATHY PRINCIPLE)

<!-- R-0048 -->
Make the minimum change that accomplishes the stated task. Do not refactor,
rename, reorganize, or clean up adjacent code as part of a bug fix or small
feature — that is a separate task and a separate commit.
<!-- /R-0048 -->

<!-- R-0049 -->
- A bug fix touches only the lines needed to fix the root cause.
<!-- /R-0049 -->
<!-- R-0050 -->
- A small feature adds only what was asked for — no "while I'm here" cleanup.
<!-- /R-0050 -->
<!-- R-0051 -->
- Pre-existing style issues, unused imports, or long lines you didn't
  introduce: leave them, unless the task is explicitly "clean up X."
<!-- /R-0051 -->
<!-- R-0052 -->
- If decomposition is genuinely required to touch a file safely, say so
  explicitly before doing it, then do only that, then make the targeted change.
<!-- /R-0052 -->
<!-- R-0053 -->
- A comment that asserts a runtime fact (a measured cost, a live-confirmed
  count, "the board has N items") cites the test, issue, or measurement date
  that backs it (harmonic-forge#329) — an unattributed number reads as
  authoritative and silently goes stale the moment reality moves past it.
<!-- /R-0053 -->

## SHARED WORKING DIRECTORY — COMMIT BEFORE YOU YIELD

Worktree isolation (`3-lane-protocol.md`'s "Per-Lane Working Directories")
prevents *cross-lane* directory collisions, but each lane's own worktree
can still end up dirty at a bad moment (e.g. Lane 1 editing docs in the
main checkout while making an unrelated commit). The following discipline
applies **within each lane's own directory**, by **every** lane:

<!-- R-0054 -->
**Never yield control — post a completion comment, hand off, stop, or
otherwise signal "done" — while leaving uncommitted changes in the shared
directory.** Every stopping point ends in a clean `git status`. This
applies equally to:
<!-- /R-0054 -->

<!-- R-0055 -->
- **Lane 1** (Claude Code) — including doc-only commits (sprint-plan
  reconciliation, rules edits); never run a broad `git add` without
  reviewing the actual file list first, and never start editing without
  confirming the working tree is clean and it's your own change producing
  the diff.
<!-- /R-0055 -->
<!-- R-0056 -->
- **Lane 2** — a "no push requested yet" completion report
  must still mean the branch itself is fully committed; an in-progress
  follow-up fix (even a small one, even one Lane 1 or the operator asked
  for) gets its own commit before the session ends, not left staged or
  unstaged for someone else to find later.
<!-- /R-0056 -->
<!-- R-0057 -->
- **Lane 3** — beyond the existing never-fixes-anything rule
  (which already bars Lane 3 from *creating* uncommitted changes), Lane 3
  must not assume an uncommitted diff it finds mid-gate belongs to its own
  run. If Lane 3 discovers uncommitted changes when starting a gate, that
  is itself a stop-and-report condition (same fast-fail principle as an
  external blocker) — not something to puzzle out solo, work around, or
  silently gate against.
<!-- /R-0057 -->

**Real incidents this rule exists to prevent** (HRSE2, 2026-07-14/15,
same overnight session): a doc-only Lane 1 sprint-plan commit swept up
Lane 2's in-progress implementation files via a broad `git add` (#227);
Lane 3 found and had to stash an unrelated uncommitted file mid-gate on
#265's run rather than touching it (correct behavior, but only possible
because Lane 3 checked first); Lane 3's gate on #274 stalled on confusion
from Lane 2's own uncommitted follow-up fix sitting in the tree; and Lane
1's own attempt to fix a related tooling issue (#276) *while* Lane 3 was
actively mid-gate compounded the confusion further by stashing/branch-
switching in the same directory Lane 3 was reading from. Four variations
of the same root cause in one session — this is a pattern, not bad luck.

<!-- R-0058 -->
**Every change to a tracked repo file happens in a dedicated per-issue
worktree and lands via a PR; work never ends outside the per-issue
worktree.** Never write while a checkout sits on `main` — branch or use a
worktree first, not after. Both halves are mechanism-backed where the
repo has it: a write outside the impl worktree while a lane is set is
denied at the tool-call level, and a stranded worktree commit is detected
after the fact — where the repo doesn't have either yet, the discipline
above is what stands in.
<!-- /R-0058 -->

## PROTOCOL FAILURES ARE CAPTURED AT ONCE (harmonic-forge#1390)

<!-- R-0432 -->
The moment a protocol failure is noticed, or the operator names one (a hook denial counts, except a precheck gate refusal, whose reason begins `precheck gate (harmonic-forge#1291):`: the gate has already logged it and `gate_report.py` surfaces the cases that are failures, so the session runs the precheck form the refusal prints and, once it passes, the call it pre-checked, capturing nothing and asking nothing; a call that needs changing is changed and pre-checked again. Any other hook denial, a precheck form that fails, a second gate refusal of a call whose precheck form passed, or a refusal the session clears any other way is captured), the session invokes the `protocol-failure` skill in the same turn without asking first, and records only through that skill's own command, never a `capture_failure.py` call composed outside it.
<!-- /R-0432 -->

## ISSUE TRACKING

<!-- R-0059 -->
New bugs and features are tracked as GitHub Issues on the project's repo, not
appended to a local backlog file. Close issues directly on GitHub when work
completes and is verified.
<!-- /R-0059 -->
