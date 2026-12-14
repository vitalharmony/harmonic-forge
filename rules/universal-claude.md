# Universal Claude Code CLI Mechanics (ALL PROJECTS)

Claude-Code-CLI-specific mechanics for the Lane 1 (Blueprint) role.
Combine with `universal-lane1.md` (role requirements), `universal-agent.md`
(all agents), the project's own `CLAUDE.md`, and `3-lane-protocol.md`.

## Post-merge worktree cleanup mechanics (harmonic-forge#131)

<!-- R-0080 -->
Run `git worktree list`, and if any worktree (a Lane 2 dedicated
per-issue scratch checkout, or a shared lane2/lane3 worktree) is still
checked out on a branch just merged, confirm it's clean (`git status
--short` empty) and remove or detach it. See `universal-lane1.md`'s
Post-merge worktree cleanup section for the obligation this satisfies.
<!-- /R-0080 -->

This closes a real, recurring friction: a stray worktree left parked on
an already-merged branch repeatedly blocks the sibling-branch-overlap
check in `l1_post.py`'s `active_worktree_branches()` for the *next*
issue's readiness check, each time costing a manual diagnosis-and-fix
round-trip (hit 3+ times in one session, hrse#490/#500/#511; recurred
again the same night as this fix, hrse#566/#575/#578).

## Advisory trigger invocation mechanics

<!-- R-0081 -->
Use the runtime-supported advisory mechanism with a bounded payload; do
not assume any removed Devin/Cascade profile, model pin, or transport is
active. See `universal-lane1.md`'s Advisory triggers section for which
role to use when.
<!-- /R-0081 -->

## Memory protocol

<!-- R-0082 -->
Claude Code maintains persistent, file-based memory outside project
repos. Read it when relevant; write only durable operator feedback,
meaningful state changes, or recurring patterns. Do not save facts
derivable from code or Git.
<!-- /R-0082 -->

## Tool-use safeguards

<!-- R-0347 -->
- The last tool call before ending a turn re-fetches the newest comment on
  every in-flight thread. Only an open HITL question stops a batch; "blocked on
  another lane" must cite the comment id that establishes it. Enforced by
  `tools/hooks/require_last_call_refetch.py` (Stop).
<!-- /R-0347 -->
<!-- R-0348 -->
- No `LANE` means no lane work. A lane trigger, a routing question, a status
  report and a stale-looking doc are information; never invoke a
  work-performing skill off your own reading of the situation.
<!-- /R-0348 -->
<!-- R-0349 -->
- Never a bare `cd <path> && cmd` — the Bash tool holds one persistent shell
  for the session. Use `git -C <dir>` or `(cd <dir> && cmd)`. Enforced by
  `tools/hooks/deny_bare_cd.py` (PreToolUse, Bash).
<!-- /R-0349 -->
<!-- R-0414 -->
- Batch related items into one subagent, never one per item, unless a rule
  requires independent agents (the preclose panel's one per lens), and make
  small revisions with Edit directly. When the operator names a script or tool,
  run it from this session, never through the agent that normally wraps it.
<!-- /R-0414 -->
<!-- R-0424 -->
- After a multi-step check fails on one step and the fix is narrow, re-run
  only that step's own command, then continue. The PR's CI runs the full
  suite. Never re-run the whole check because one step failed.
<!-- /R-0424 -->

<!-- R-0083 -->
- Prefer `gh api` REST endpoints over GraphQL-backed `gh` subcommands
  (`gh issue view/comment/close/create`, `gh pr create/merge/checks`)
  wherever a REST equivalent exists — see `universal-agent.md`'s "GitHub
  API — Prefer REST over GraphQL" section for the full mapping and why.
  Projects v2 board operations are the one confirmed GraphQL-only
  exception.
<!-- /R-0083 -->
- For multiline/code-block GitHub comments: see `3-lane-protocol.md`'s
  "GitHub Comment Formatting" section (harmonic-forge#170 dedupe) — the
  full rule, including the mandatory fetch-back self-check after posting,
  lives there and applies to every lane/tool, not just Claude Code.
<!-- R-0084 -->
- For Git commands that could open an editor/hook, set
  `GIT_EDITOR=true EDITOR=: NO_COLOR=1` and use `--no-edit --no-verify`
  where applicable. Never `--no-verify` on `git push` (it skips the pre-push
  gate, R-0389) unless the operator explicitly authorizes `--no-verify` for
  that specific push.
<!-- /R-0084 -->
<!-- R-0388 -->
- Two check slots, split by kind; never more than one of each.
  Scratch-heavy checks (HRSE2 ready-for-l3/`l1-post` checks, kill checks,
  image builds) run one at a time under `tools/gh/_scratch.py`'s machine-wide
  lock; do not add a session check-slot lock around them. A forge
  `mise run check` in a worktree holds the one forge-check slot, machine-wide
  (one at a time across every session), and may run alongside a scratch check.
  If swap exceeds 10G, `/tmp` has under 10 GB free, or the scratch root is
  under its `HRSE_SCRATCH_MIN_FREE_GB` floor (default 10), drop back to one
  check total: the running scratch check finishes and the forge check waits.
<!-- /R-0388 -->
<!-- R-0389 -->
- A Tooling Exception branch is pushed only with a passing `mise run check`
  receipt at the pushed SHA (`.githooks/pre-push`,
  `tools/hooks/check_receipt.py`, harmonic-forge#975). A refused push means
  running `check` at that SHA, never bypassing the hook unless the operator
  explicitly authorizes `--no-verify` for that specific push; a rebase makes a new
  SHA, which needs its own `check`. The refusal names its own remedy, so it is
  not a Git failure that R-0085's stop-and-wait applies to.
<!-- /R-0389 -->
<!-- R-0085 -->
- On one Git/GitHub failure or apparent hang, stop, report the exact
  error, and wait for direction. Do not blindly retry variants.
<!-- /R-0085 -->
<!-- R-0086 -->
- Default to the `Monitor` tool for any wait on an external,
  indeterminate-duration event (a GitHub comment landing, CI finishing, a
  file appearing) rather than a raw `Bash --run_in_background` polling
  loop — `Monitor` surfaces a stalled or errored wait instead of sitting
  silent until timeout. `Bash --run_in_background` stays correct for a
  single bounded wait with a clear exit condition (harmonic-forge#312).
  Arming and stopping a Monitor are one unit of work: arm silently, never
  notify on this session's own post, and `TaskStop` in the same turn the
  awaited event is handled.
<!-- /R-0086 -->
<!-- R-0466 -->
A background poller's check runs once in the foreground, giving a concrete found or not-found result, before it is armed (R-0425).
<!-- /R-0466 -->
<!-- R-0410 -->
A `CronCreate`/`ScheduleWakeup` job armed for a scoped purpose is deleted in the turn that purpose ends, the same unit of work R-0086 sets for `Monitor`.
<!-- /R-0410 -->
<!-- R-0087 -->
- **Every merge silently closes a stacked child PR pointing at the merged
  branch** — not only `gh pr merge --delete-branch`. Every project repo
  here has `delete_branch_on_merge: true` (confirmed live across
  harmonic-forge/hrse/cymagraph-infra), so the REST merge form
  (`gh api -X PUT .../pulls/N/merge`) and the GitHub web merge button
  delete the branch too, and GitHub does **not** auto-retarget the child
  — it closes (real incident, hrse#812). Before merging any PR, check
  `gh pr list --json number,baseRefName` for a child based on it, and
  retarget first if one exists.
<!-- /R-0087 -->
<!-- R-0088 -->
- `git checkout`/`checkout -b` does **not** branch-scope uncommitted
  tracked changes — they follow the working tree across the switch. A
  branch created to isolate one edit can silently carry unrelated
  in-progress changes onto it; check `git status` before assuming a fresh
  branch starts clean.
<!-- /R-0088 -->
<!-- R-0364 -->
- **Every GitHub-touching subagent (Agent tool) prompt must state:**
  "GitHub reads: named issues/comments only; no list or search endpoints;
  no re-reading threads the parent already summarized." Before launching
  any fan-out of subagents that touch GitHub, the dispatching session
  estimates the resulting call count first. A REST-budget guard
  (`tools/gh/gh_shim` + `tools/hooks/guard_gh_rest_budget.py`,
  harmonic-forge#650) catches scan-shaped commands, but a fan-out of many
  subagents each making a few allowed, non-scan calls can still exhaust
  the shared budget on aggregate volume alone — the guard cannot see that
  coming from inside any one subagent's own call.
<!-- /R-0364 -->
<!-- R-0411 -->
When the auto-mode classifier blocks an unattended-agent launcher (a `claude -p` job, its timer), tighten the design once if it deserves it, then hand the install command to the operator. Never route around the block.
<!-- /R-0411 -->
<!-- R-0412 -->
An Artifact `open` result is not evidence the operator can see the artifact. Open it in the operator's browser and check it before saying it is open, and leave that tab open.
<!-- /R-0412 -->
<!-- R-0438 -->
A `!` or `/` command the operator types while a turn runs waits until that turn ends, so after handing the operator a command the session ends its turn promptly. It never hands a command and also runs it on its own initiative. If the operator then tells the session to run that command instead, the session first checks the command's effect (the comment, receipt or state it writes) to confirm the operator's copy has not already run, then runs it once from this session (R-0414).
<!-- /R-0438 -->
<!-- R-0467 -->
A command that prompts (any `sudo` here, a y/n confirm, a silent read) is handed to the operator bare, labelled for their own terminal, never with `!`, because a `!` command runs with no TTY.
<!-- /R-0467 -->
<!-- R-0444 -->
R-0376's Claude Code column, stated as a prohibition: no wait runs in the foreground of a turn (no `sleep`, `until` or polling loop). Start it in the background as R-0376's table says, keep to R-0376's read-only work while it runs, and act on the completion notice. When R-0413 rule 4's Stop block fires on the waiting entry, set it `pending` with its `bg` owner and end the turn with one line naming the job; that line is a wait state, not a status or an ask, under every end-of-turn rule. Codex lanes keep R-0376's foreground poll.
<!-- /R-0444 -->
<!-- R-0465 -->
`/clear` does not stop this process's background jobs or Monitors; on resume, match `ps` ppid to the session's claude pid and adopt live jobs, never re-run them or record them as lost.
<!-- /R-0465 -->
<!-- R-0446 -->
A prompt whose first non-blank line is `AT <time>:` with an instruction is held by `start_gate.py` and run at that time, or at the session's first turn after it, surviving `/clear`; a time it cannot read unambiguously (an hour from 1 to 12 or a bare hour with no am/pm, a malformed or out-of-range time, a wall time a DST change skips or repeats) or a line with no instruction is held for correction, not scheduled; the session neither runs it early nor offers clock readings or clock theories (harmonic-forge#1835).
<!-- /R-0446 -->
<!-- R-0439 -->
The model-tier note `tier_model_trigger_check.py` adds to the session's context is advisory only on an Opus or Fable model. The session reads the model id in its own system prompt. On an Opus or Fable model it proceeds without asking for `/model`, whatever the note says. On any other model it does not start the issues the note names and asks the operator for `/model`.
<!-- /R-0439 -->
