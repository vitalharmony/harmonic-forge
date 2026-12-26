# Your first ticket

This page follows one small issue through the lanes: a command prints the wrong
file name in its error message. It shows who acts, what appears on the issue and what
can stop the work. It states no rules. Each step links to the section of the
[3-lane protocol](../3-lane-protocol.md) or its rules that does, and that section decides.

You need the [Quickstart](../README.md#quickstart) done, and one session for each lane.
The Quickstart installs the launchers and creates the folders for Lanes 2 and 3. `doctor`
reports anything still missing and prints its fix. The
[launchers](../3-lane-protocol.md#per-lane-working-directories--git-worktree)
`lane1`, `lane2` and `lane3` start them, each in its own folder. Each folder needs its own
links, as the Quickstart says.

| Step | Who acts | What appears on the issue | What can stop it |
|---|---|---|---|
| 1. File | you, or Lane 1 | the problem and its acceptance criteria | the [filing bar](../rules/universal-agent.md#the-filing-bar--three-tests-in-order-hrse-2026-08-14) |
| 2. Hand off | Lane 1 | the handoff: root cause, exact change, test cases | an [unclear spec](../3-lane-protocol.md#lane-1--blueprint-reference-tool-claude-code) |
| 3. Implement | Lane 2 | a completion report with the branch and commit | a [blocker, or repeated failed fixes](../3-lane-protocol.md#lane-2--muscle-qualified-agents-see-adr-007--8) |
| 4. Gate | Lane 3, after you approve its test spec and authorize the run | the test spec, then PASS or FAIL with evidence | a [failed or blocked check](../3-lane-protocol.md#hitl-gate-language) |
| 5. Merge and close | you, or Lane 1 on your word | the pull request and a closing comment | a [missing instruction from you](../rules/lane-shorthand.md#close--one-compound-instruction-not-three-approvals) |

## 1. File the issue

You describe what the command printed, what it should print, and how anyone can tell
that it is fixed. That last part becomes the acceptance criteria that Lane 3 tests.

## 2. Lane 1 writes the handoff

Lane 1 reads the code, finds the line that builds the message, and posts a handoff from
the [template](../templates/lane1-handoff.md). For this issue it names one file, one
line and one test case: run the command on a missing file and read the message.

- What Lane 1 does and does not do: [Lane 1](../3-lane-protocol.md#lane-1--blueprint-reference-tool-claude-code).
- When a second reader checks the design first: [Pre-flight second read](../3-lane-protocol.md#pre-flight-second-read--catching-a-bad-design-before-lane-2-starts).
- When Lane 2 posts a plan before any code: [Plan-first](../3-lane-protocol.md#plan-first-implementation--reviewing-lane-2s-plan-before-credits-burn).

## 3. Lane 2 implements it

You tell the Lane 2 session to implement the issue, with one of the
[lane triggers](../rules/lane-shorthand.md#operator--lane-triggers), or its belt picks the
issue up. It reads the issue and
the handoff from GitHub, fixes the line on a branch in its own worktree, and posts a
report. Lane 1 reviews that report against the code, then opens the pull request.

- What Lane 2 does and does not do: [Lane 2](../3-lane-protocol.md#lane-2--muscle-qualified-agents-see-adr-007--8).
- Where its worktree comes from: [Per-issue worktree](../3-lane-protocol.md#per-issue-implementation-worktree--distinct-from-the-fixed-per-lane-worktree-above).

## 4. Lane 3 gates it

Lane 3 writes a test spec from the acceptance criteria. You approve the spec, then
separately authorize the run. Lane 1 posts that authorization on the issue, and Lane 3
waits for it. Then Lane 3 runs the command on a missing file, posts what was printed, and
reports PASS or FAIL.

- What each status means: [Lane status tokens](../rules/lane-shorthand.md#lane-status-tokens).
- What you authorize, and where a result goes next: [HITL gate language](../3-lane-protocol.md#hitl-gate-language).
- What happens on a second FAIL in a row: [Cross-lane thrashing](../3-lane-protocol.md#cross-lane-thrashing--the-sticky-wicket-circuit-breaker).

## 5. You say close, and Lane 1 merges

After a PASS you type [`close`](../rules/lane-shorthand.md#close--one-compound-instruction-not-three-approvals)
with the issue's key. Lane 1 merges the pull request and closes the issue.

## When a change takes a shorter path

A change to development tooling can skip some of these steps. Which changes, and what
replaces the steps, is in
[Tooling Exception](../3-lane-protocol.md#tooling-exception--devtest-tooling-skips-the-full-loop).
