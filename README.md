# harmonic-forge

**The Vital Harmony AI Platform** — an Internal Developer Platform for AI-assisted engineering.

It defines one workflow, one rule set, and one toolchain that every project and
every AI agent at Vital Harmony operates from. Projects don't invent their own
process; they inherit this one and override only where they genuinely differ.

> *The platform IS the product.*

**Status:** v0.5.0 ([notes](release-notes/v0.5.0.md),
[roadmap](docs/ROADMAP.md)). The protocol is in daily production use across two
active projects, and one command installs it into an app repo; support for other
coding agents and IDE panels is still landing.
**License:** [MIT](LICENSE) · **Public by design** — see [Why this repo is public](#why-this-repo-is-public).

---

## The core idea

**The maker is never the grader.**

Work moves through three lanes with strict role separation. The agent that
writes the code never decides whether the code is good, and the agent that
grades it never gets to fix what it finds. Each lane runs in its own context,
its own working directory, and under its own directive file.

That constraint is the whole architecture. Everything else in this repo exists
to enforce it, distribute it, or keep it honest.

```
[GitHub Issue] ──▶ [ Lane 1 ] ──▶ [ Lane 2 ] ──▶ [ Lane 3 ] ──▶ [ PR ]
                   Blueprint      Muscle          Control Gate
                   diagnose       implement       verify, never fix
                   spec           to the spec     pass / fail
                        ▲                              │
                        └────────── FAIL ──────────────┘
```

| Lane | Role | Never does |
|---|---|---|
| **Lane 1 — Blueprint** | Diagnoses the problem, writes the implementation spec, posts a structured handoff | Never implements production code |
| **Lane 2 — Muscle** | Implements strictly against the handoff spec | Never invents scope, never runs the gate, never opens PRs |
| **Lane 3 — Control Gate** | Verifies against the spec with live evidence, returns PASS or FAIL | **Never fixes anything** — a failing test is the protocol working |

Lanes are defined by *role*, not by vendor. The reference implementations have
been Claude Code, Devin, and Codex in various combinations; a lane's tooling is
swappable, its constraints are not. The `LANE` environment variable, set once at
session launch by the `lane1`/`lane2`/`lane3` launchers, is what the enforcement
hooks actually key on.

---

## Capabilities

### Rules that travel
`rules/` holds the lane role directives, language guardrails and the Lane 3 gate
spec. A rule fixed once is fixed everywhere on the next pull.

<!-- generated:rule-files -->
`sync_rules.py` delivers 3 universal rule files from `rules/` into every project's `.claude/rules/`: [`backend-python.md`](rules/backend-python.md) (copy), [`frontend-typescript.md`](rules/frontend-typescript.md) (copy), [`lane-shorthand.md`](rules/lane-shorthand.md) (link). A rule with `paths:` is a copy, because Claude Code does not load a linked one.
<!-- /generated -->

Every rule has a stable ID in the [rule index](docs/reference/rules.md). Override
precedence between platform rules and a project's own files is stated in
[`rules/universal-agent.md`](rules/universal-agent.md).

### Agents that are project-agnostic
<!-- generated:agents -->
5 universal subagents in `agents/`, every one linked into each project's `.claude/agents/` (full descriptions in [the agent and skill catalogue](docs/reference/agents-and-skills.md)):

- [`ai-review-queue-synthesis`](agents/ai-review-queue-synthesis.md)
- [`pitch-inspection`](agents/pitch-inspection.md)
- [`preclose-inspection`](agents/preclose-inspection.md)
- [`product-strategy`](agents/product-strategy.md)
- [`sticky-wicket`](agents/sticky-wicket.md)
<!-- /generated -->

### Skills that are opt-in
`skills/` holds distributable Claude Code skill directories. Unlike agents,
**nothing here distributes just by existing** — a skill's description is
surfaced and directly invocable the moment it's linked, so a project opts in by
naming each skill in its own `.claude/platform-skills.toml`. Every skill is listed
in the [agent and skill catalogue](docs/reference/agents-and-skills.md).

### Enforcement that isn't prose
Prose rules proved insufficient on their own, repeatedly, so the constraints
that kept getting violated became executable hooks in `tools/hooks/`. Each hook
wired by the lane hooksets or this repo's `.claude/settings.json`, the event it
runs on, the file that wires it and the rules it enforces is in the
[hook reference](docs/reference/hooks.md). Codex wiring is not listed there. Everything
forge puts in a repo or a session, hooks included, is in the
[piece list](docs/reference/pieces.md).

### Shared tooling
- **`tools/gh/`** — repo-agnostic GitHub helpers. `gh_issue.py` (create + board
  placement), `post_comment.py` (self-checking `--body-file` posts), a call
  cache, and a closing-keyword guard. `--repo` is mandatory with no default,
  because a default once caused a mis-post.
- **`tools/transaction-log/`** — a project-agnostic renderer that derives the
  transaction-log view from git when it is read (the
  `mise run transaction-log` task), so a session can see what other sessions
  did since a boundary. Nothing is committed (harmonic-forge#883).
- **`tools/lane/`** — the `lane1`/`lane2`/`lane3` launchers that put a session in
  the right worktree with the right role signal.
- **`gh-as`** — per-process GitHub account scoping, so credential isolation
  survives concurrent sessions without anyone reaching for `gh auth switch`.
- **`templates/golden-path/`** — a reference `mise.toml` and `process-compose.yaml`
  for a project's service lifecycle, so every project starts and restarts the
  same way.

---

## Architecture

```
harmonic-forge/
├── harmonic-forge.md          # full platform specification (start here)
├── 3-lane-protocol.md         # condensed, agent-readable operational protocol
├── sync_rules.py              # bootstrapper: symlink into a project (--pull updates this checkout)
├── mise.toml                  # this repo's own tasks
├── rules/                     # universal directive files
├── agents/                    # project-agnostic subagents
├── skills/                    # opt-in distributable skills
├── templates/                 # handoff, HITL review, golden path
├── tools/                     # gh, hooks, lane launchers, transaction log, worktree
├── docs/decisions/            # platform ADRs
└── .githooks/pre-commit       # rejects direct commits to main
```

Each project keeps its own sovereignty and layers on top:

```
{project}/
├── CLAUDE.md                  # project context + pointer back here
└── .claude/
    ├── rules/   → from harmonic-forge/rules/ (symlinks; a rule with `paths:` is a copy)
    ├── agents/  → symlinks into harmonic-forge/agents/   (all, automatically)
    └── skills/  → symlinks into harmonic-forge/skills/   (opt-in only)
```

**Two structural decisions worth knowing:**

**Handoffs are permanent.** The prevailing public pattern treats an inter-agent
handoff as disposable — written to a temp directory, never committed. This
platform inverts that deliberately: a Lane 1 handoff is a permanent comment on
the GitHub issue it belongs to. Same handoff discipline, different retention
decision, because the audience here is cross-issue pattern analysis and an
auditable trail of why each change was made — not one developer's single session.

**Every lane gets its own working directory.** Lanes run in separate `git
worktree`s, and implementation work goes in a fresh per-issue worktree rather
than any shared checkout. This is not a style preference: concurrent checkouts
in a shared directory silently destroyed in-flight work often enough that the
worktree rule is now enforced by tooling.

---

## How a change actually moves

1. **An issue exists.** Nothing enters a lane without one. It carries a Tier
   model-routing field, and deep work triggers the high-tier model gate.
2. **Lane 1 diagnoses and specs.** It reads the code, finds the root cause, and
   posts a structured handoff to the issue — root cause, explicit spec, test
   cases, load-bearing assumptions marked verified or asserted. If the design had
   real alternatives or rests on unverified assumptions, `pitch-inspection` reads
   the draft first.
3. **HITL gate.** A human approves the handoff before credits burn. For larger
   work Lane 2 posts its *plan* first and gets that reviewed before implementing.
4. **Lane 2 implements** against the spec, in its own worktree, and posts a diff
   summary back to the issue. It does not push, open PRs, or file issues.
5. **Lane 3 verifies** with live evidence — real requests, real logs, real counts,
   not a re-reading of the source — and returns PASS or FAIL. On FAIL it reports
   and stops. It never fixes.
6. **Two consecutive FAILs** on one issue triggers `sticky-wicket`, on the theory
   that repeated incremental fixes that aren't converging mean the approach is
   wrong.
7. **PR, human merge.** Only the platform owner merges into `harmonic-forge`.

**The Tooling Exception:** dev and test tooling changes skip the full loop. The
gate exists to protect production behavior, and applying it to a script that only
developers run costs more than it protects. The exception is explicit, scoped,
and documented in `3-lane-protocol.md` — not an ad-hoc bypass.

---

## Quickstart

**What you need first:**

| Tool | Version | Without it |
|---|---|---|
| `git` | 2.36 or later | step 1 cannot clone, and the lane installer refuses |
| `python3`, first on `PATH` | 3.12 or later | `doctor` reports an error, and some platform tools fail |
| [`mise`](https://mise.jdx.dev) | any | the protocol's `mise run` commands do not run |
| `bash`, first on `PATH` | 4.4 or later | the lane launchers do not run |
| GNU coreutils (`timeout`, `readlink -f`) | any | the lane launchers do not run |
| [GitHub CLI](https://cli.github.com) (`gh`), logged in | any | no lane can read or post to an issue |
| An agent CLI: Claude Code or Codex | Claude Code 2.1.328 or later, Codex 0.157 or later | a launcher refuses to start a lane |

It runs on Linux, on macOS, and on Windows through WSL2:

- **macOS:** its own `bash` is too old, and it has no `timeout`. Run `brew install bash coreutils`,
  and keep Homebrew's folder first on `PATH`.
- **WSL2:** keep your project on the Linux file system, not under `/mnt`. Forge cannot stop
  Windows from going to sleep during a session, so change that in Windows.

Your project is a git checkout whose `origin` is a GitHub repo with a `main` branch.
`merge-record` is this repo's own required check: your repo does not get it. In this repo it also
needs the operator's merge grant on record (`tools/gh/merge_grant.py`).
Steps 2 and 3 are for a checkout that was never linked to the platform. Run steps 2 to 4
in one shell, in your project's directory.

```bash
# 1. Clone the platform (public, no credentials needed)
git clone https://github.com/vitalharmony/harmonic-forge.git ~/harmonic-forge

# 2. Wire a project into it
cd /path/to/your-project
python3 ~/harmonic-forge/sync_rules.py --project .
# Lanes run the core hooks only; a settings file that is already there stays as it is
mkdir -p ~/.config/harmonic-forge
[ -f ~/.config/harmonic-forge/instance.toml ] || echo 'lane_hook_overlay = "none"' > ~/.config/harmonic-forge/instance.toml
# The lane launchers go here. Add this line to your shell startup file too
export PATH="$HOME/.local/bin:$PATH"
# Register the repo, link the lane launchers and create its lane worktrees. PREFIX: one letter for its issues, not L
python3 ~/harmonic-forge/tools/onboard/app_install.py --prefix PREFIX
# Check the install at any time: prints each problem with its fix, writes nothing
python3 ~/harmonic-forge/tools/onboard/doctor.py

# 3. Name the platform skills this project uses, link them, and check the result
#    (a list that is already there stays as it is: add a name to it by hand)
[ -f .claude/platform-skills.toml ] || echo 'skills = ["verification-gate"]' > .claude/platform-skills.toml
python3 ~/harmonic-forge/sync_rules.py --project .
python3 ~/harmonic-forge/sync_rules.py --project . --verify

# 4. Refresh later: the first command updates the platform, the second relinks this checkout
python3 ~/harmonic-forge/sync_rules.py --pull
python3 ~/harmonic-forge/sync_rules.py --project .
```

Step 4 follows `main`. To stay on releases instead, name one once, with its number for `vX.Y.Z`:

```bash
git -C ~/harmonic-forge fetch --tags origin
git -C ~/harmonic-forge switch --detach vX.Y.Z
```

From then on, in your project's directory, `python3 ~/harmonic-forge/tools/onboard/upgrade.py` moves
the platform to the newest release, says what changed, and ends with the command that goes back.
Add `--verify-only` to look first. It works from v0.5.0. After each move, run
the second command of step 4, because a release can add rules to link.

Of the files these steps create or change, commit only `.claude/platform-skills.toml`,
`.claude/forge.toml`, `.claude/gate-adapter.json` and each `CLAUDE.md` or `AGENTS.md` that the
installer added a section to (if yours is a link to another file, that file). Push them to
`main` before the first ticket: the lane worktrees come from `origin/main`. The links
these steps create point into this machine's checkout, so do not commit them. Git does not carry
them: run `sync_rules.py --project .` in every clone and worktree, each lane's folder included. The
`verification-gate` skill runs only once the project has a
`.claude/verification-gate.config.json` that names its own check commands
([schema](skills/verification-gate/schema/verification-gate.config.schema.json)).

Then follow [one small ticket through the lanes](docs/first-ticket.md), and read
[`3-lane-protocol.md`](3-lane-protocol.md) before pulling your own. To run the lanes in
VS Code or a JetBrains IDE, read [the IDE guide](docs/ide.md).

**Plain sessions.** For each repo in [`projects.toml`](projects.toml),
`python3 ~/harmonic-forge/tools/onboard/sync_pieces.py --all` writes every forge hook that is
not for lanes only, and forge's permission rules, into the repo's own
`.claude/settings.local.json`, so a plain `claude` session there gets them too. In such a
session a protection that crashes or hangs refuses the call; any other hook that fails lets it
through with a warning ([the exceptions, and how to recover](docs/hook-lockout-recovery.md)).
The start text opens by saying that the pieces are loaded, not enforced, and a session with
`LANE` set that the lane launcher did not start is told to use the launcher. Updating the forge
checkout runs the sync by itself, and each lane launch runs it for its own repo. It skips a
repo where git does not ignore that file, and it never removes a permission rule.

The sync needs `lane_hook_overlay` in your
[`instance.toml`](docs/agent-foundation.md#per-user-instance-settings-harmonic-forge1505),
which also decides which operator hooks a plain session gets. With none declared it writes
nothing at all.

A repo can leave out a piece whose level is `optional` in
[the piece list](docs/reference/pieces.md), in its `projects.toml` entry and with a reason:

```toml
[project.opt_out]
mypy_cwd_trap = "no Python in this repo"
```

An opt-out of any other piece, of one that the sync does not write (a skill, an agent or a rule,
for example), or without a reason, is named by the sync and ignored.

To be told when those hooks go missing, add the entry in
[`user_pieces_notice.json`](tools/hooks/user_pieces_notice.json) to your user settings file; its
comment says how. A plain session then starts with one line when a registered repo has lost its
hooks, or when it runs in a second clone that is not registered, and the line says what to
do about it. It cannot speak when `disableAllHooks` is set.

**Onboarding a repo for Lane 3.** A repo's lane facts live in its
[`projects.toml`](projects.toml) `[project.protocol]` table, whose header
documents every key. The Lane 3 keys, and one for Lane 1:

| Key | Required | Set it when |
|---|---|---|
| `runs_lane3` | yes | the repo has its own Lane 3 gate worktree |
| `lane3_begin_task` / `lane3_end_task` | yes | always; the mise tasks that open and close a Lane 3 session |
| `lane3_env_task` | no | Lane 3's worktree owns its own env files instead of linking the main checkout's |
| `lane3_preflight_task` | no | `lane3_begin_task` refuses on state checkable without side effects (pins, leases, ports); the gate-readiness sweep runs it and refuses if Lane 3's worktree lacks it (R-0434) |
| `lane1_raw_post_comment` | no | Lane 1 must post through its wrappers, so raw `post-comment` calls are refused |
| `lane_task_overrides` | no | the repo replaces a shared lane task with its own version |

The five lane tasks every repo needs are in one file,
[`lane-tasks.toml`](tools/onboard/lane-tasks.toml), so a fix there reaches every repo that
includes it. `forge-onboard --apply` adds the include to the repo's `mise.toml`, never a copy of
a task. Without `--apply` it reports a declared task that is missing, a shared file that is not
there or does not load, and a local copy that hides a shared task.

**Working on this repo itself:**
```bash
git config core.hooksPath .githooks   # required — direct commits to main are rejected
mise run commit                       # stage + commit
mise run transaction-log              # recent commits, rendered from git
```

The verification gate is a mise task: see the [task index](docs/reference/tasks.md),
where `ci-check` is what CI runs and what a fork runs.

Contributing from outside? Start with [`CONTRIBUTING.md`](CONTRIBUTING.md).

Linux, macOS and WSL2. The [Quickstart](#quickstart) lists what macOS and WSL2 need.

---

## Why this repo is public

Every project's GitHub access is fully isolated — no shared identity, no
machine-global token reaching across client boundaries, each project's tooling
resolving credentials from that project's own gitignored env file.

`harmonic-forge` being public is the exception that makes that work cleanly: it
is the one thing every project reads without needing any credential at all.

**Working across accounts:** use [`tools/gh/gh-as`](tools/gh/gh-as), never
`gh auth switch`. `gh auth switch` mutates global state and will change the
active identity for every other session on the machine; `gh-as` scopes `gh` to
a named account for one process and has nothing to undo.

```bash
gh-as --init <account>                    # one-time, per account
gh-as <account> gh issue list -R owner/repo
gh-as <account> python3 some_script.py
```

**Per-project identity (harmonic-forge#804).** You rarely need `gh-as` by hand for
lane work: every lane entrypoint acts as its project's registered `account` in
`projects.toml`, through that account's slot (`${GH_ACCT_HOME:-~/.config/gh-accounts}/<account>`),
set once per process and inherited by every `gh` child. It clears an inherited
`GH_TOKEN`/`GITHUB_TOKEN` (which `gh` ranks above the slot) and refuses if the slot
authenticates as a different login. An unregistered repo is refused, never routed to
the global login. `git push` uses the same slot through a per-repo credential helper
that `forge-onboard --apply` writes and `forge-onboard` checks. The mechanism lives in
[`tools/onboard/manifest_identity.py`](tools/onboard/manifest_identity.py).

**Retired credential locations.** `~/.config/gh-harmonicarchitect` and
`~/.config/gh-vitalharmony` (ad hoc config directories) and the keyring-backed `gha`
shortcut are superseded by the `gh-as` slots above; `tools/gh/gha` is a thin alias to `gh-as`.
The repo copy is not installed by itself: after merge, replace the old keyring-backed
file with `ln -sf ~/harmonic-forge/tools/gh/gha ~/.local/bin/gha` (`gh-as` is installed
the same way). The tmux lanes workspace launcher is installed the same way:
`ln -sf ~/harmonic-forge/tools/lane/lanes-claude ~/.local/bin/lanes-claude`. The two directories are left in place, unused, and are removed by the
operator after one clean week. The lane launchers export the slot directory, and nothing
in lane tooling reads the retired ones.

---

## Operator commands

The lines the operator types to steer a lane. This table only indexes them: each command's grammar and authority live in the linked section of [`rules/lane-shorthand.md`](rules/lane-shorthand.md) or the named skill, never here.

| Command | What it does | Defined in |
|---|---|---|
| `L2D`, `L2S`, `L3P`, `L3F`, `L3S`, `L<N>B` | Lane status tokens: a pointer to a lane's report | [Lane status tokens](rules/lane-shorthand.md#lane-status-tokens) |
| `Plan`, `Implement` / `Fix`, `Spec`, `AE` + issue key | Start a lane's next step on an issue | [Operator → lane triggers](rules/lane-shorthand.md#operator--lane-triggers) |
| `close` + issue key | PR, merge and close as one instruction | [`close`](rules/lane-shorthand.md#close--one-compound-instruction-not-three-approvals) |
| `EOQ` or an unmarked message | Queue behind the work in flight | [`EOQ`](rules/lane-shorthand.md#eoq--end-of-queue-the-default-for-any-unmarked-mid-turn-message) |
| `NOW` | Interrupt the work in flight | [`NOW`](rules/lane-shorthand.md#now--interrupt) |
| `BATCH` + issue keys | Pre-authorize merges for the named issues | [`BATCH`](rules/lane-shorthand.md#batch--pre-authorize-a-multi-issue-merge-pass) |
| `IMC` + issue keys, on a `BATCH` line | Waive the Tooling Exception review for the named issues | [`IMC`](rules/lane-shorthand.md#imc--per-issue-waiver-of-the-tooling-exception-review) |
| `FORCE` + issue key + optional mode | Override one named gate refusal | [`FORCE`](rules/lane-shorthand.md#force--the-operators-preclose-override) |
| `PARK` + issue key | Let an open issue leave a lane's task list | [`PARK`](rules/lane-shorthand.md#park--the-operator-lets-an-open-issue-leave-a-lanes-task-list) |
| `RESUME` [+ repo letter] | Restart a session after `/clear`: queue, belt, loop, orphan report | [`RESUME`](rules/lane-shorthand.md#resume--the-operator-restarts-a-session-after-clear) |
| `SCAN` + repo letter + scope | Allow one bounded GitHub scan | [`SCAN`](rules/lane-shorthand.md#scan--the-operator-allows-one-bounded-gh-scan) |
| `UI` + issue key (plan or digest) | Approve a rendered-UI change | [`UI`](rules/lane-shorthand.md#ui--the-operators-approval-of-a-rendered-ui-change) |
| `H`, `F`, `I`, `O`, `K`, `Y`, `D`, `P` | Repo prefixes for issue keys | [Repo prefixes](rules/lane-shorthand.md#repo-prefixes) |
| `/afk on\|off\|status` | Afk mode | [`skills/afk/SKILL.md`](skills/afk/SKILL.md) |
| `/auto-ae on\|off\|status` | Auto-AE for live `BATCH` leases | [`skills/auto-ae/SKILL.md`](skills/auto-ae/SKILL.md) |

---

## Documentation

| Document | What it's for |
|---|---|
| [Operator commands](#operator-commands) | Index of every operator command line |
| [`harmonic-forge.md`](harmonic-forge.md) | Full platform specification — philosophy, structure, topology, registry |
| [`3-lane-protocol.md`](3-lane-protocol.md) | Condensed, agent-readable operational protocol |
| [`rules/`](rules/) | The universal directive files themselves |
| [`docs/decisions/`](docs/decisions/) | Platform ADRs |
| [`templates/lane1-handoff.md`](templates/lane1-handoff.md) | The handoff format |
| [`tools/gh/README.md`](tools/gh/README.md) | Shared GitHub tooling and its guardrails |

---

## Provenance

This platform was built primarily from its own operational failures. Most rules
here exist because something broke, was diagnosed, and the diagnosis was distilled
into a rule — the incident record in the project issue trackers is the primary
source, and the rules are downstream of it.

Where external work shaped the design, it is credited here.

**[Platform Engineering](https://platformengineering.org)** — the framing this
repo is organized around: golden paths that make the right way the easy way,
self-service onboarding from a single bootstrapper, and treating the platform as
a versioned product with its own backlog rather than a pile of shared config.

**Lance Martin (Anthropic), "Designing loops with Fable 5" (June 2026)** — two
distinct contributions:

- *External validation of the lane separation.* The maker-never-grader principle
  was arrived at independently here, from real incidents, before any external
  corroboration existed. Martin's continual-learning benchmark then quantified
  the same structure: an independent verifier in its own context window, seeing
  only the artifact and the rubric, verified up to **73%** of answers, versus
  **7–33%** when a model critiqued its own work in its own context. Anthropic's
  framing in the same material — *"tuning a standalone evaluator to be skeptical
  is far more tractable than making a generator critical of its own work"* —
  matches the Lane 3 design directly.
- *The five-rung memory ladder*, adopted as the explicit quality bar for every
  durable memory entry on the platform: **fail → investigate → verify → distill
  → consult.** A memory that stops at "fail" is a diary entry; one that reaches
  "distill" is a rule the next session can act on.

**Anthropic, "Loop engineering: Getting started with loops"** — independently
recommends the same shape for code review: a second agent, in fresh context.

**Matt Pocock's [`/handoff` skill](https://github.com/mattpocock/skills)** (MIT) —
the most widely adopted public treatment of inter-agent handoffs. The Lane 1
handoff format was compared against it directly, and three deltas were adopted:
a gate-variant field, an explicit no-secrets line, and a considered decision on
pointers versus verbatim duplication. The formats agree on fundamentals; where
they diverge, the divergence is now deliberate rather than accidental — see the
retention decision under *Architecture* above.

**The AI Review Queue.** External research reaches this platform through a
standing pipeline rather than ad hoc: analysis briefs are batch-synthesized by
the `ai-review-queue-synthesis` agent into a single deduplicated recommendation
set, every repo-state claim is verified live against the actual checkouts and
backlog, and the output is a filing proposal a human acts on. Ideas become issues
only after that verification step, which is why the provenance above is short and
specific rather than a reading list.

---

© 2026 Vital Harmony LLC · Released under the [MIT License](LICENSE).
