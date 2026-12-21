---
name: afk
description: The operator's `/afk on|off|status` surface for afk mode (harmonic-forge#1338). A UserPromptSubmit hook acts on the operator's typed prompt, in any lane or none. Do NOT invoke this skill on your own initiative; only the operator types it.
---

# afk

The toggle is
`tools/hooks/afk_toggle.py`, which acts at `UserPromptSubmit` on what the
operator types; a model-invoked Skill call fires no `UserPromptSubmit`.

## What the operator types

The whole prompt, nothing else on the line:

| Prompt | Effect |
|---|---|
| `/afk on` | Typed in Claude Code (Codex has no `/afk` hook). Turns afk on (interactive session, any lane or none): writes `~/.claude/state/afk/state.json`. |
| `/afk off` | Turns it off, from any session, and lists every queued command from every workspace, exactly once, as data (time, cwd, JSON-escaped command) for the session to re-run, never as runnable shell, and moves the queue to a `drained-<UTC ts>.jsonl` archive. Then it lists the open task-list entries waiting on the operator (`operator`) of every live Claude Code session and of the typing session, one group per session with its lane and cwd, then their background (`bg`) entries in one `Background, check:` group; a queued command is never clipped (one cut by the message budget is named by its archive line), and the first line counts every record, file or entry that could not be read (`<u> not read`), so no read failure is ever invisible; a session whose window was closed and a session's pre-`/clear` task list are not listed. Says **STILL ON** if the state cannot be removed. |
| `/afk status` or `/afk` | Reports the state; writes nothing. |

Anything else (prose around the command, tool output, a file) changes nothing.

## What afk does while it is on

- `tools/hooks/afk_defer.py` denies every command `batch_auth.decide()` would
  ask about (issue close in any form, a GraphQL mutation, an unauthorized
  merge) and every command one of four close or irreversible-op hooks asks
  about because it could not read it (harmonic-forge#2016), and queues it, so
  the turn continues. Such a command is queued once per asking hook,
  up to three lines, each naming its `gate`.
- The approval prompt truncates a long command on the iOS app and in the
  VS Code extension; the drained archive (`drained-<UTC ts>.jsonl`) holds every
  queued command complete, byte for byte, and is the record to read before
  approving a re-run (harmonic-forge#2016, operator Q34).
- Belt, Lane 2 and Lane 3: see `belt-and-suspenders` and `lane3-gate-platform`
  (idle cutoff after 60 minutes; `B` posts plus one push instead of chat
  questions; never an auto-AE for a Tier P spec).
- A no-LANE (Advisor) session appends each question for the operator to
  `research/<date>-afk-questions.md`, pushes once with
  `python3 ~/harmonic-forge/tools/lane/ntfy.py push --key <key> --text "<ask>"`
  (no `--lane`: with `LANE` unset the helper keys the push as `none`),
  and continues read-only work.

## What to do when this skill is invoked

If this turn carries the afk hook's message, reply with that line verbatim.
Otherwise reply only: `/afk status` shows the current afk state. Never state an
afk state you did not read in this turn's hook message, and add nothing else. Do not write any file or post any comment (a model-invoked Skill call
changes no state).

## While afk is on (harmonic-forge#1338)
Every lane reads this section while afk is on. "Do not invoke" above refers only to the Skill tool, which toggles nothing; it does not mean skip this text.
afk is on while `~/.claude/state/afk/state.json` exists (the operator types `/afk on|off|status`; never read or write the file to change it).
- **Idle cutoff:** after 60 minutes of wall time with no lane action (a verified post by `l1_post.py`, `l2_post.py` or `post_lane_discussion.py`, recorded per lane; the belt's heartbeat is never an action, and idle time counts from `/afk on` when the lane has not acted since), the watcher prints one `afk-idle-cutoff <lane>` line per afk episode. On it, stop the Monitor (`TaskStop`) and delete the loop's cron (`CronDelete`). No operator line is needed. Until that line arrives, step 4's re-arm still applies: the Monitor lives 30 minutes and the cutoff is 60, so a Monitor left to expire would never announce it. After the line, do not re-arm.
- **Lane 2:** a question for the operator is never asked in chat. Post `L2B` with `l2_post.py --kind blocked`, naming what is owed, then push once with `python3 ~/harmonic-forge/tools/lane/ntfy.py push --lane $LANE --key <issue> --text "<what is owed>"`, then take the next queued item.
- **Lane 3:** the same with `L3B` and the push (`lane3-gate-platform`); a Tier P spec gets `L3B` plus a push, never an auto-AE.
