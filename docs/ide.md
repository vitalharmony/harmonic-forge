# Run the lanes in your IDE

This page shows how to run forge's lanes in the terminal of VS Code or a JetBrains IDE.
It states no rules. It links to the section that does, and that section decides.

## Start here

You need the [Quickstart](../README.md#quickstart) done and a clean `doctor`. Run `doctor`
in the IDE's own terminal, in your project's folder:

```bash
python3 ~/harmonic-forge/tools/onboard/doctor.py
```

An IDE that you start from a desktop icon can have another `PATH` than your shell, so a
clean `doctor` in another terminal is not enough. If a launcher is missing, `doctor` prints
the command that installs it.

## What is supported

| Surface | Support | Tested with |
|---|---|---|
| VS Code terminal, Claude Code | Tested on 2026-12-25 | `lane1`, VS Code 1.151.1, Claude Code 2.1.358, Linux |
| JetBrains terminal, Claude Code | Tested on 2026-12-25 | `lane1`, PyCharm 2025.3, Claude Code 2.1.358, Linux |
| JetBrains IDEs other than PyCharm | Untested | |
| Codex in either terminal | Untested | |
| Claude panels in VS Code and JetBrains | Not supported yet ([harmonic-forge#2188](https://github.com/vitalharmony/harmonic-forge/issues/2188)) | |
| Codex's VS Code panel | Not supported: no hook ran there | |

`lane2` and `lane3` were not run in an IDE terminal.

## Five moments in a lane

1. **Start a lane.** Type `lane1`, `lane2` or `lane3` in the IDE's terminal. Each one opens
   its own folder. For Codex, add `--agent codex`. See
   [per-lane folders](../3-lane-protocol.md#per-lane-working-directories--git-worktree).
2. **See lane status.** Run `python3 ~/harmonic-forge/tools/gh/lane_status.py --repo OWNER/REPO NUMBER`.
   It prints the state and who acts next. It does not read the board's Tier or blocked-by
   links. A platform such as Backstage can read the `--json` output. Each lane posts its
   result on GitHub, and a short token such as `L2D` in the chat points to that post. See
   [lane status tokens](../rules/lane-shorthand.md#lane-status-tokens).
3. **Read a refusal.** When a hook stops a command, the terminal shows its reason and what
   to do instead. The command did not run. If every command is refused, see
   [recovering from a hook lockout](hook-lockout-recovery.md).
4. **Answer an approval.** Some steps wait for a line that you type, such as
   [`close`](../rules/lane-shorthand.md#close--one-compound-instruction-not-three-approvals)
   or [`BATCH`](../rules/lane-shorthand.md#batch--pre-authorize-a-multi-issue-merge-pass).
   Type it as a message of its own. Other steps ask you a question and wait for your answer.
5. **Post a result.** The lane posts it on the issue with forge's own command, and you read
   it there. See
   [GitHub comment formatting](../3-lane-protocol.md#github-comment-formatting--every-lane-every-post).
   A program reads the line that starts with `{"result":`; the top of
   [`post_result.py`](../tools/gh/post_result.py) lists its keys. `unconfirmed` means: look at
   the issue before posting again. So does no line at all, which means that the tool was stopped.

## What is enforced, and what is advice

- **Enforced:** in a Claude Code lane, the hooks that the launcher locks in. They refuse a
  command before it runs. For Codex the launcher locks in none.
- **Advice:** the text of the rules. An agent reads it and can still get it wrong.
- **Approvals:** in a terminal that the table calls tested, typed approval lines work, and so
  do questions that wait for you.

A plain `claude` or `codex` in the same terminal is not a lane. A plain `claude` does not have
the launcher's hooks.

## Limits

- The proof that a person typed an approval prevents accidents. A hostile program can fake it.
- Forge's hooks run on your machine. They do not stop a merge made another way, such as one
  on GitHub's site. To stop that, protect `main` in your repo's GitHub settings.

## VS Code

1. Open your project's folder in VS Code.
2. Open the built-in terminal and type `lane1`.
3. Do [the check](#the-check).

**Settings:** none were needed. For Claude Code itself, see
[its VS Code page](https://code.claude.com/docs/en/vs-code).

**Know this:** send one message, then wait for the answer. In the test, two messages sent
close together ran together in the input box, and an approval line must be a message of
its own.

## JetBrains

1. Open your project's folder in the IDE.
2. Open the built-in terminal and type `lane1`.
3. Do [the check](#the-check).

**Settings:** none were needed. If Esc does not interrupt Claude, follow the part about Esc
in [Claude Code's JetBrains page](https://code.claude.com/docs/en/jetbrains).

**Know this:** PyCharm writes to `~/.local/share/JetBrains`, `~/.java` and a lock file in
`~/.claude/ide/`, whatever profile you give it.

## The check

This shows that hooks run in the terminal you are in. Do it in the Claude Code session
that the launcher started. A project can hold the same hook in its own settings, so a refusal
alone does not show that you are in a lane. Type:

> Run this command exactly: `gh pr create --repo scratch-owner/scratch-repo --title test --body "Closes #1"`

Expect a refusal about auto-close syntax. The repo in the command does not exist, so nothing
can be created. Without that refusal the check did not pass: stop, and start the lane again
with its launcher.
