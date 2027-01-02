# Recovering from a hook lockout

Every PreToolUse handler forge registers declares `"onFailure": "block"`
(harmonic-forge#1608). The files are `.claude/settings.json`,
`tools/lane/lane_hooks.json` and `tools/lane/lane_hooks.operator.json`, and
`tools/lane/lane_hookset.py` refuses a lane set with a PreToolUse handler that
lacks the key. The two lane lists are generated: change
`tools/registry/pieces.core.toml` or `pieces.operator.toml`, then run
`mise run pieces-generate`. With the key, a hook that cannot run refuses the tool call
instead of letting it through. A refusal hook that silently stops running is
the failure this prevents. The cost is that a hook which fails on every call
locks the session out of the tools it guards.

A plain session, one that no lane launcher started, gets its hooks from the repo's
`.claude/settings.local.json`, which `tools/onboard/sync_pieces.py` writes
(harmonic-forge#2206). There the key is on the PreToolUse hooks whose level is
`protection` ([the piece list](reference/pieces.md)) and on no other, so a crash of a
`standard` or `optional` hook lets the call through with a warning.

## Symptom

Every guarded tool call is refused with a message like:

```
PreToolUse:Bash hook error: ... failed; blocking because onFailure is "block"
```

Bash, Edit, Write, MultiEdit and NotebookEdit are all refused, and Read is
refused too (`compaction_reload_probe.py` guards `Bash|Read`). The message
names the hook that failed. Your own commands do not cause this, and retrying
them will not help.

## Causes

| Cause | What it looks like |
|---|---|
| `python3` is missing from the hook shell's `PATH` | every keyed handler fails to start, on every tool |
| A shared module on forge main is broken (`shell_parse.py` or `block_lane1_status_claims.py`, which other hooks import) | nearly every hook that imports it exits non-zero; `block_raw_board_scan.py` instead catches the ImportError and allows every call (see § Exceptions) |
| `tasklist_hold.py` is missing, or a module it imports is broken (`tasklist_owed.py`, `repos.py`, `turn_question.py` or `session_model.py`) | every TaskUpdate is refused, and in a lane session every TaskCreate too (harmonic-forge#1613) |
| `refusal_record.py` is missing or broken (harmonic-forge#1782: every PreToolUse and Stop guard prints its answer through it) | every guard that imports it at load is refused on every call. The twelve that import it only at a refusal still allow an ordinary call; when one of them would refuse, it crashes instead, which also refuses the call. A guard registered with `\|\| true` (§ Exceptions) is the other way round: its crash exits 0, so a refusal becomes an allow |
| One hook crashes on a particular input | only calls of that shape are refused; `tools/hooks/test_hook_crash_contract.py` exists to catch this before merge |
| A hook times out | the call is refused after the handler's `timeout`. A network-bound hook can time out on a GitHub stall: `block_missing_preclose_inspection.py` makes 7 s `gh` reads plus a 12 s fetch under a 25 s timeout, so a stall refuses a close or merge (the safe direction; retry once GitHub answers) |

## Recovery (from a terminal outside Claude)

There is no way out from inside the session, by design. The lane launch passes
the hook set inline with `disableAllHooks: false`, so nothing the session can
edit removes it. Recover from an ordinary terminal:

1. Check the interpreter:

   ```
   command -v python3
   ```

   If it prints nothing, fix `PATH` (or the mise/pyenv shim) for the shell
   the CLI starts hooks in, then relaunch.

2. Check the forge checkout the hooks run from. This is the forge root the
   launcher resolved (harmonic-forge#1526), `~/harmonic-forge` by default:

   ```
   git -C ~/harmonic-forge status
   git -C ~/harmonic-forge log --oneline -5
   ```

   Run the hook the refusal names, by hand, to see its traceback:

   ```
   echo '{"tool_name":"Bash","tool_input":{"command":"ls"},"cwd":"/tmp"}' | python3 ~/harmonic-forge/tools/hooks/<hook>.py; echo "exit=$?"
   ```

   Revert or fix the broken module (`git -C ~/harmonic-forge revert <sha>`, or
   restore the file from the last good commit).

   In a plain session this is the whole recovery: its settings name the same
   scripts, so a fixed script takes effect on the next tool call. Do not delete
   the lines from `.claude/settings.local.json`: the next sync writes them back.
   If the script is gone for good, the next sync removes its line.

   A revert runs no git hook, so the hook lines forge wrote into each registered
   repo's `.claude/settings.local.json` stay as they were. A lane launch
   brings its own repo's lines up to date. For every repo at once:

   ```
   python3 ~/harmonic-forge/tools/onboard/sync_pieces.py --all
   ```

3. Relaunch the lane sessions. A running session keeps the hook set it was
   launched with, and its hook scripts are read from the forge root on each
   call, so a fixed module takes effect on the next tool call. A changed hook
   set takes effect only on a new launch.

4. If the user-level `~/.claude/settings.json` also carries the key, fix it
   the same way.

## Exceptions: hooks whose crash does not reach the CLI

Two of these are protections, so for them a crash does not refuse the call in any
session: `auto_ae_toggle.py` and `precheck_gate.py`. Their reasons are below.

Some keyed hooks catch their own failures and exit 0, so a crash in them
allows the call instead of refusing it, key or no key. Four groups:

- The handlers registered as `f=...; [ -f "$f" ] && python3 "$f" || true`.
  The `|| true` turns a crash into exit 0; a timeout or invalid JSON still
  refuses. The nine below keep it, each for the reason given.
- Five unguarded hooks with an internal catch-all around the whole decision:
  `precheck_gate.py`, `guard_gh_rest_budget.py`, `model_tier_gate.py`,
  `block_unchecked_push.py` and `mypy_cwd_trap.py` (its catch-all is in
  `main`, around `decision`).
- Guarded hooks that also catch everything inside `main`: `precheck_lint.py`,
  `worktree_busy_guard.py`, `block_blind_repeat.py`, `require_ci_plan.py`,
  `gate_feedback_memory_write.py`, `afk_defer.py` and `enforce_belt_arming.py`.
  Without the guard, a crash in the decision would still allow the call. For the
  last four, a broken module-level import would then refuse it.
- One hook that swallows a broken import: `block_raw_board_scan.py:46-50`
  catches an ImportError of `shell_parse` and sets `command_segments` to
  None, and `:65` then allows every call.

The PreToolUse hooks that keep the guard (harmonic-forge#1613; the test
`test_only_the_documented_hooks_hide_a_crash_behind_the_guard` pins this list):

| Hook | Handlers | Why it keeps the guard |
|---|---|---|
| `precheck_lint.py` | 2 | Fails open by design: a lint fault never blocks a call |
| `worktree_busy_guard.py` | 2 | Fails open by design: only its deny path may block |
| `block_blind_repeat.py` | 2 | Fails open by design: any fault allows |
| `require_ci_plan.py` | 2 | Fails open by design. Only the guard allows the call when `shell_parse` or `ci_plan` is broken |
| `gate_feedback_memory_write.py` | 2 | Fails open by design: a crash must not block an unrelated write. Only the guard covers a broken `memory_lint`, `memory_promotion` or `capture_failure` |
| `afk_defer.py` | 2 | Fails open by design: `batch_auth` still asks. Only the guard covers a broken `afk_toggle` |
| `enforce_belt_arming.py` | 2 | Fails open by design: a broken guard must not wedge a lane. Only the guard covers a broken `shell_parse` |
| `auto_ae_toggle.py` | 2 | Its own guard already denies on an error, and it imports only the standard library at load. It imports `refusal_record` when it refuses, so with that module broken a refusal becomes an allow |
| `deny_retired_belt_sweep.py` | 2 | A backstop for a flag that no longer exists. It imports only the standard library at load and has no catch-all, so an odd payload crashes and is allowed. It imports `refusal_record` when it refuses, so with that module broken a refusal becomes an allow |

Separate from crashes: two hooks allow a command they cannot tokenize, by
design. `block_stale_script_execution.py:219-222` (a `command_segments`
ValueError means the command is not checked) and `block_inline_prose.py:120`
(a parse failure fails open). That is an "unparseable input allows" path, not
a swallowed crash. Any other exception in `block_stale_script_execution.py`
reaches the CLI, so a crash there refuses the call like any keyed hook.
