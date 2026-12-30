#!/usr/bin/env bash
# The closed agent registry (harmonic-forge#322 AC2/AC3/AC9, ADR-007 § 3).
#
# Sourced by tools/lane/_cli_launch.sh, itself sourced by lane1/lane2/lane3 --
# the same one-line pattern _gh_config_dir.sh already established. No parse
# step that can fail at launch, and no dependency added to the one script that
# must work before anything else does (ADR-007 § 9: "the launchers themselves
# become the highest-consequence code in the platform").
#
## Why a table and not a `case`
#
# The handoff argued a `case` cannot satisfy AC3. That is not actually true --
# `*) echo ...; exit 1;;` rejects an unknown agent perfectly well. The real
# argument is AC2 and AC9: the registry has to hold *data* per agent -- a
# version floor, a per-lane flag set, a per-lane deny list, an operator-facing
# display name. A `case` holds control flow, not a table, and expressing four
# parallel attributes across three agents as branching logic is exactly where
# drift between "the flags Lane 3 injects" and "the flags Lane 3 refuses to
# have removed" becomes invisible. Those two lists MUST be derivable from one
# declaration or AC4 rots the first time someone adds a flag to one and not the
# other. Here they are: AGENT_LANE_POLICY declares the flag, and
# registry_lane_denied_tokens derives the deny list from it.
#
## Fields
#
# Per agent:
#   AGENT_DISPLAY            operator-facing name -- AC7's `--why` string
#   AGENT_VERSION_MIN        minimum supported version, floored at the MINOR
#                            unless it names a patch (claude, harmonic-forge#1645)
#   AGENT_VERSION_QUALIFIED  the exact patch version qualification was run at
#   AGENT_ENV_PREFIX         env(1) words prepended to the launch command;
#                            a token `VAR=@default@` means `VAR=${VAR:-default}`
#   AGENT_DEFAULT_FLAG       a flag injected unless the caller passed it
#   AGENT_DEFAULT_FLAG_ENV   env var supplying that flag's value
#   AGENT_DEFAULT_FLAG_VALUE fallback when that env var is unset
#   AGENT_MODEL_FLAG         launch-default model flag, same injection rule
#   AGENT_MODEL_FLAG_ENV     env var supplying the model
#   AGENT_EFFORT_FLAG        launch-default effort flag, same injection rule
#   AGENT_EFFORT_FLAG_ENV    env var supplying the effort level
#   AGENT_EFFORT_LEVELS      accepted effort values, space-separated
#   AGENT_LAUNCH_REFUSED_ENV env vars whose presence refuses the launch
#   AGENT_POLICY_FLAG       the flag a per-lane policy file is passed with
#   AGENT_POLICY_CHECK       precondition check on that file: `toml`, `json`
#                            or `none`
#   AGENT_HOOK_SET           the Forge lane hook set file beside the launcher,
#                            passed through AGENT_POLICY_FLAG; "" loads none
#   AGENT_HOOKS_REFUSED_ENV  env vars that disable hooks, refusing the launch
#   AGENT_SETTINGS_ENV_ALLOWED  the only keys a user or managed settings `env`
#                            block may set at a lane with a hook set
#
# Per agent x lane, keyed "<agent>:<lane>":
#   AGENT_MODEL_FLAG_VALUE   fallback model when its env var is unset; ""
#                            injects nothing
#   AGENT_EFFORT_FLAG_VALUE  fallback effort, same rule
#   AGENT_LANE_POLICY        policy filename under tools/lane/policies/, or ""
#                            for a DECLARED-EMPTY slot (NC7 -- a later issue
#                            fills a slot rather than reopening the launcher)
#
## Version floors are MINOR, not patch (AC9)
#
# Deliberate. Two of the three CLIs moved between this issue's handoff
# (2026-08-22: claude 2.1.239, codex-cli 0.149.0) and its implementation
# (2026-08-28: 2.1.250, 0.150.1). ADR-007 already handles version-specific
# qualification separately, in the parity suite (harmonic-forge#325) -- "a cell
# is qualified against a CLI version… a CLI upgrade invalidates the cell until
# the suite is re-run". A patch-pinned floor HERE would just generate false
# alarms on every routine `npm -g` update while duplicating that mechanism. A
# floor's job is catching a genuinely too-old CLI; the qualified patch version
# is recorded alongside so the parity suite's claim stays precise.
#
# One exception, Claude (harmonic-forge#1645, operator D62): its floor names a
# patch, 2.1.328, the first release whose Code Mode no longer runs
# UserPromptSubmit hooks on scripts' output. Before it a script's output could
# reach a prompt hook, so with the launcher no longer disabling Code Mode, an
# older CLI is a safety gap, not a routine update. The launcher compares the
# patch only when the floor names one; Codex stays minor-only.

declare -A AGENT_DISPLAY=(
  [claude]="Claude Code"
  [codex]="Codex"
)

# codex floor 0.157 (harmonic-forge#754): the launcher now injects
# `--no-daemon` (AGENT_SESSION_FLAGS below), verified live on 0.157.0 and not
# verified on anything older. An older CLI that lacks the flag would refuse it
# loudly as an unknown argument, never launch unguarded -- the floor turns that
# opaque clap error into a named launcher refusal.
declare -A AGENT_VERSION_MIN=(
  [claude]="2.1.328"
  [codex]="0.157"
)

# claude 2.1.322: the CLI the harmonic-forge#1307 `--settings` hook-merge probe
# ran on (tools/lane/probe_hook_merge.py re-measures it after an update). It
# sits below claude's floor deliberately: the floor is a safety minimum (D62),
# this records where the probe ran. Requalifying is its own issue (#1645).
declare -A AGENT_VERSION_QUALIFIED=(
  [claude]="2.1.322"
  [codex]="0.157.0"
)

# Per-agent `env ...` prefix for the launch command; empty means none.
declare -A AGENT_ENV_PREFIX=(
  [claude]=""
  [codex]=""
)

# harmonic-forge#179: flag injection broke Codex's own argument parsing, so
# Codex gets bare passthrough. Claude's `--permission-mode` default is
# deliberately suppressed when the caller passes the flag explicitly -- an
# intentional override affordance operators use today, retained unchanged at
# every lane including Lane 3 (harmonic-forge#322, Lane 1 decision 3).
declare -A AGENT_DEFAULT_FLAG=(
  [claude]="--permission-mode"
  [codex]=""
)
declare -A AGENT_DEFAULT_FLAG_ENV=(
  [claude]="LANE_PERMISSION_MODE"
  [codex]=""
)
declare -A AGENT_DEFAULT_FLAG_VALUE=(
  [claude]="auto"
  [codex]=""
)

# harmonic-forge#665: a lane's model comes from the launch, never from whatever
# ~/.claude/settings.json last held -- `/model` confirmed with Enter rewrites
# that file, which silently re-routed every lane. The default model AND effort
# are set here per lane (harmonic-forge#1325), by operator ruling 2026-11-09:
# Lane 1 opus, Lanes 2 and 3 sonnet, all at medium. That replaced the earlier
# ruling that effort had no fallback.
#
# NOT `LANE_MODEL`: both tier hooks read a set LANE_MODEL as "skip the check"
# (tier_model_trigger_check.py, model_tier_gate.py), so feeding it into --model
# would switch escalation off on every lane. Codex: empty, per #179 above.
declare -A AGENT_MODEL_FLAG=(
  [claude]="--model"
  [codex]=""
)
declare -A AGENT_MODEL_FLAG_ENV=(
  [claude]="LANE_DEFAULT_MODEL"
  [codex]=""
)
declare -A AGENT_MODEL_FLAG_VALUE=(
  [claude:1]="opus" [claude:2]="sonnet" [claude:3]="sonnet"
  [codex:1]=""      [codex:2]=""        [codex:3]=""
)
# harmonic-forge#1250: the flag that loads the route-floor mod (tools/routing/mod).
# Empty for an agent that has no mods, so a Codex launch carries nothing.
declare -A AGENT_PLUGIN_DIR_FLAG=(
  [claude]="--plugin-dir"
  [codex]=""
)
declare -A AGENT_EFFORT_FLAG=(
  [claude]="--effort"
  [codex]=""
)
declare -A AGENT_EFFORT_FLAG_ENV=(
  [claude]="LANE_DEFAULT_EFFORT"
  [codex]=""
)
declare -A AGENT_EFFORT_FLAG_VALUE=(
  [claude:1]="medium" [claude:2]="medium" [claude:3]="medium"
  [codex:1]=""        [codex:2]=""        [codex:3]=""
)
declare -A AGENT_EFFORT_LEVELS=(
  [claude]="low medium high xhigh max"
  [codex]=""
)

# Refused rather than warned about. CLAUDE_CODE_EFFORT_LEVEL outranks skill
# `effort:` frontmatter (code.claude.com/docs/en/model-config), which would
# silently defeat turn-scoped escalation. ANTHROPIC_MODEL is read by
# session_model.launch_model() BEFORE the argv --model, so the tier hooks would
# judge a different model than the one this launcher chose. The
# ANTHROPIC_DEFAULT_*_MODEL remaps are the same failure one step removed: the
# CLI resolves the `opus`/`sonnet` alias through them, so `--model opus` could
# run Sonnet while every hook reads "opus" from argv. Checked in the launcher's
# environment AND in Claude settings `env` blocks (_cli_launch.sh).
declare -A AGENT_LAUNCH_REFUSED_ENV=(
  [claude]="CLAUDE_CODE_EFFORT_LEVEL ANTHROPIC_MODEL ANTHROPIC_DEFAULT_OPUS_MODEL ANTHROPIC_DEFAULT_SONNET_MODEL ANTHROPIC_DEFAULT_FABLE_MODEL ANTHROPIC_DEFAULT_HAIKU_MODEL"
  [codex]=""
)

# harmonic-forge#1307: environment that drops hooks, so a lane started with it
# would lose guards: the Forge lane hook set, the project's deny hooks, or the
# user-level ones. Built from every CLAUDE_CODE_* name in the installed 2.1.322
# binary, not from `--help` text (which is how CLAUDE_CODE_RESTRICTED was
# missed); each one here was measured with `probe_hook_merge.py --real-run
# --env NAME=1`, and the names reviewed and left out are classified in the
# issue's L2D. Re-run that sweep after a CLI update. Checked in the launcher's
# own environment only, a separate table from AGENT_LAUNCH_REFUSED_ENV: that
# one's refusal says the variable would override the launch model/effort, and
# these would disable the lane's guards. Settings `env` blocks are not checked
# against this list: they are deny-by-default (AGENT_SETTINGS_ENV_ALLOWED).
#   CLAUDE_CODE_SIMPLE            what `--bare` sets: no hook runs (measured)
#   CLAUDE_CODE_SAFE_MODE         what `--safe-mode` sets: no hook runs (measured)
#   CLAUDE_CODE_RESTRICTED        what `--restricted` sets: project and user-level
#                                 hooks do not run, only `--settings` ones (measured)
#   CLAUDE_CODE_USE_COWORK_PLUGINS  user settings are read from
#                                 cowork_settings.json, not settings.json: the
#                                 user-level hooks do not run (measured)
declare -A AGENT_HOOKS_REFUSED_ENV=(
  [claude]="CLAUDE_CODE_SIMPLE CLAUDE_CODE_SAFE_MODE CLAUDE_CODE_RESTRICTED CLAUDE_CODE_USE_COWORK_PLUGINS"
  [codex]=""
)

# harmonic-forge#1307 (pass 2 rescope): Claude settings `env` blocks are
# deny-by-default at a lane launch. AGENT_HOOKS_REFUSED_ENV above covers only
# the launcher's own environment; a name list cannot cover a settings `env`
# block, which reaches every hook process (a `PATH` there swaps the interpreter
# every set hook runs under). At an agent with a hook set, project and local
# `env` blocks may set no key at all, and the user and managed blocks may set
# only the keys listed here. Seeded by operator ruling 2026-11-11 with exactly
# the keys in the operator's user settings that day. Adding a key is a review
# of what it does to hook processes, in its own issue.
# CLAUDE_CODE_PLUGIN_DIRS (harmonic-forge#2132): names folders of mods to load. It
# loads `tools/approval/mod` in every session and changes no hook's environment.
declare -A AGENT_SETTINGS_ENV_ALLOWED=(
  [claude]="CLAUDE_CODE_DISABLE_FEEDBACK_SURVEY CLAUDE_CODE_ENABLE_TODO_TOOLS CLAUDE_CODE_PLUGIN_DIRS"
  [codex]=""
)

# hrse#1703 AC6: reaches the chat surface a comment-time validator cannot
# see, the same way AGENT_DEFAULT_FLAG already reaches `--permission-mode`.
# Claude Code's `--append-system-prompt` is a verified, documented flag --
# it appends to (does not replace) the base system prompt. Codex gets none,
# same as AGENT_DEFAULT_FLAG above and for the identical reason
# (harmonic-forge#179: flag injection broke Codex's own argument parsing).
declare -A AGENT_SYSTEM_PROMPT_FLAG=(
  [claude]="--append-system-prompt"
  [codex]=""
)

# harmonic-forge#1307: the one Forge-owned declared set of lane hooks, a file
# beside the launcher. `_cli_launch.sh` validates it with `lane_hookset.py
# build` after the rules pull and passes it to every Claude lane as ONE inline
# `--settings` JSON value (merged with the Lane 3 policy where one is
# installed), so the session runs the set in any project. A set that is
# missing, empty or schema-invalid refuses the launch. Codex is out of scope: it
# loads hooks from a per-project `.codex/hooks.json`, so it gets none here and
# its launch is unchanged.
declare -A AGENT_HOOK_SET=(
  [claude]="lane_hooks.json"
  [codex]=""
)

# AGENT_SESSION_FLAGS / AGENT_SESSION_DENIED -- harmonic-forge#754.
#
# Flags injected at EVERY lane so the session's tool commands and hooks run in
# the launcher's own process tree and inherit LANE/LANE_AGENT. MCP servers do
# NOT inherit LANE even in-process -- Codex builds their environment explicitly
# (measured live, harmonic-forge#754). The guards are hooks and shell commands,
# so they are covered; an MCP tool that shells out or posts is not.
# Codex 0.157's interactive TUI otherwise hands execution to a shared
# `codex app-server --managed-daemon` that `systemd --user` started with no
# LANE at all (measured live via /proc/<pid>/environ: the CLI had LANE=2, the
# daemon and the MCP servers it spawned for that session had none), silently
# disabling every LANE-keyed guard. `--no-daemon` ("Run without the shared
# background server, even if it is already running", `codex --help`, 0.157.0)
# makes that structurally impossible regardless of what daemon is running, so
# the launcher neither restarts nor trusts one. `codex exec` already ran
# in-process on 0.157.0 (verified live); the flag is top-level, so it still
# applies to an `exec`/`resume`/`fork` subcommand in the passthrough.
#
# AGENT_SESSION_DENIED is the passthrough that would undo it, refused by the
# same AC4 deny check as `--sandbox`: a second `--no-daemon` is a hard clap
# error ("cannot be used multiple times"), and `--remote` routes the TUI to an
# app server this launcher did not start -- it parses silently alongside
# `--no-daemon` (verified), so it is refused rather than left to precedence.
#
# harmonic-forge#756: the two `sandbox_workspace_write.exclude_*` keys stop
# Codex's `workspace-write` policy from making `/tmp` and `$TMPDIR` writable
# roots. Codex protects `<root>/.git` of every writable root with a tmpfs
# mount, and for a root with no `.git` bwrap creates that mount point ON THE
# HOST -- an empty `/tmp/.git` that every `git` discovery under /tmp then
# walked into (verified live, codex-cli 0.157.0). `sandbox_mode =
# "workspace-write"` is global in ~/.codex/config.toml, so this applies at
# every lane, not only the lanes that pass `--sandbox`. Each Codex lane gets
# a private TMPDIR instead (AGENT_LANE_ADD_DIR, `_cli_launch.sh` step 4b).
#
# `-c` is last-wins and these are injected before passthrough, so a caller's
# `-c sandbox_workspace_write.exclude_slash_tmp=false` would silently undo
# them (pitch-inspection NC4). harmonic-forge#840 (sticky-wicket verdict and
# operator ruling Q3): a Codex lane refuses EVERY caller `-c`/`--config` and
# `-p`/`--profile`, in spaced, `=`-glued and glued forms, rather than deciding
# which config keys are dangerous. The key-prefix matcher this replaced kept
# losing to Codex's own TOML parsing (a quoted key, then whitespace around the
# key), and the recorded `-p/--profile` ceiling closes with it. A setting a
# lane needs belongs in AGENT_SESSION_FLAGS, not on the command line. Still
# not covered, recorded rather than claimed: a caller's own `--add-dir /tmp`
# (`--add-dir` is repeatable and never denied, see AGENT_LANE_ADD_DIR below).
declare -A AGENT_SESSION_FLAGS=(
  [claude]=""
  [codex]="--no-daemon -c sandbox_workspace_write.exclude_slash_tmp=true -c sandbox_workspace_write.exclude_tmpdir_env_var=true"
)
# harmonic-forge#878: `--settings` is denied at EVERY Claude lane, not only at
# Lane 3 where the policy slot already derives it. It is single-valued, so a
# Lane 3 caller's own `--settings` would replace the launcher's policy file,
# and at Lanes 1 and 2 it is the one passthrough that could hand a session the
# Lane-3-only allow rule (or any other) from an untracked file.
#
# harmonic-forge#1307: since every Claude lane now carries the Forge lane hook
# set in that `--settings`, a caller's own would also replace the set. The four
# flags after it drop hooks outright (`claude --help`, 2.1.322): `--bare` skips
# them, `--safe-mode` starts with all customizations off, and `--setting-sources`
# and `--restricted` make the CLI ignore project settings, losing every
# project-specific hook.
declare -A AGENT_SESSION_DENIED=(
  [claude]="--settings --bare --safe-mode --setting-sources --restricted"
  [codex]="--no-daemon --remote -c --config -p --profile --full-auto --approve-for-me -s"
)

# The flag a lane's settings reach the CLI with. At every Claude lane it carries
# the one merged `--settings` value: the Forge lane hook set, plus the Lane 3
# policy at Lane 3 when installed (harmonic-forge#1307).
declare -A AGENT_POLICY_FLAG=(
  [claude]="--settings"
  [codex]=""
)
declare -A AGENT_POLICY_CHECK=(
  [claude]="json-immutable"
  [codex]="none"
)
# harmonic-forge#878 sticky-wicket PATCH: a policy that WIDENS (an allow rule)
# must be unwritable by the agent's own uid, or any session can widen it before
# the next launch. json-immutable reads an absolute, installed path and refuses
# unless it is owned by this uid and not group/other-writable, in a directory
# with the same property. A MISSING installed policy launches without it: for a
# widening policy, absence only means the classifier keeps prompting -- the
# opposite of a restricting policy, where absence is the unsafe direction.
declare -A AGENT_POLICY_REQUIRED_OWNER=(
  [claude]="0"
  [codex]=""
)

# AGENT_NAME_FLAG -- harmonic-forge#1014. The flag that sets the session's
# display name (what Remote Control shows), given the lane's LANE_LABEL by
# _cli_launch.sh unless the caller passed its own. Empty = the agent has no
# such flag, and its launch tuple is unchanged.
declare -A AGENT_NAME_FLAG=(
  [claude]="--name"
  [codex]=""
)

# Every agent x lane slot is declared, including the empty ones. An absent key
# is a registry integrity failure (see registry_assert_integrity), never a
# silently-unprotected lane.
declare -A AGENT_LANE_POLICY=(
  # harmonic-forge#878: the first Claude lane policy. A `--settings` file whose
  # only content is one `permissions.allow` rule for the root-owned
  # /usr/local/libexec/hrse-gate-run wrapper, so a Lane 3 session's sanctioned
  # Tier P run is not denied by the auto-mode classifier. `--settings` merges
  # `permissions.allow` with the user's file (probed live on #878), so the file
  # carries only its own rule. An ABSOLUTE value is the installed, root-owned
  # copy (tools/gate/install-hrse-gate.md); the repo's
  # policies/claude-lane3.json is only its reviewed source. Lanes 1 and 2 stay
  # empty: they gain nothing. harmonic-forge#1531: `@instance:<key>` names the
  # installed path through instance.toml (the operator's is
  # `lane3_policy = "/usr/local/share/hrse-gate/claude-lane3.json"`); absent
  # launches without one. AGENT_POLICY_CHECK and AGENT_POLICY_REQUIRED_OWNER
  # stay here, never in instance.toml.
  [claude:1]="" [claude:2]="" [claude:3]="@instance:lane3_policy"
  [codex:1]=""  [codex:2]=""  [codex:3]=""
)

# AGENT_LANE_ADD_DIR / AGENT_LANE_SANDBOX -- harmonic-forge#644, #840.
#
# harmonic-forge#840 (operator ruling 2026-09-30, "codex launches with no
# sandbox, ever"): every Codex lane slot is `danger-full-access`, so the
# launcher injects it at Lanes 1, 2 and 3 whatever ~/.codex/config.toml says,
# and a caller cannot put a sandbox back (`--sandbox`, `-s`, `--full-auto`,
# `--approve-for-me`, and every `-c`/`-p` override are denied). Approvals are unchanged. The
# cross-family reviewer (cross_family_call.sh) keeps its own explicit
# `--sandbox`. The `/tmp` exclusion flags and `--add-dir` roots below are
# no-ops without a sandbox and are left in place (#840 AC7).
#
# Same NC7 pattern as AGENT_LANE_POLICY above: every agent:lane slot is
# declared; the add-dir list is populated at every Codex lane since
# harmonic-forge#756. Two tables, not one, because their
# live-verified Codex flag semantics differ (harmonic-forge#644 Plan,
# Delegated Judgment 1): `--add-dir` is repeatable, so it is injected
# unconditionally below and never denied -- a caller's own `--add-dir` still
# applies alongside it. `--sandbox` hard-errors on a second occurrence
# ("cannot be used multiple times"), so a caller-supplied one cannot be
# "inject unless given" without risking a silent override to
# `danger-full-access`; it goes on the deny list instead, the same mechanism
# that makes a declared policy flag un-removable (registry_lane_denied_tokens).
#
# harmonic-forge#756: each slot is a SPACE-SEPARATED LIST of paths relative to
# $HOME (empty still means "none"); `_cli_launch.sh` step 4b `mkdir -p`s each
# and injects one `--add-dir` per entry. Every Codex lane gets its private
# TMPDIR root `.cache/codex-lane-tmp/lane<N>` (the launcher also exports
# TMPDIR there), because `/tmp` and `$TMPDIR` are no longer writable roots
# (AGENT_SESSION_FLAGS above). Lane 2 gains `@projects/.worktrees`,
# the per-issue worktree root that replaced `/tmp/<repo>-<N>-impl`; an entry
# starting `@projects/` is under instance.toml `projects_root`, not $HOME
# (harmonic-forge#1529), expanded by `registry_add_dirs` below. Lanes 2
# and 3 gain `.cache/cymagraph`, where HRSE2's `mise run restart`/`pc-up`/
# `gate-restart` keep the host-wide launch lock and process-compose log
# (hrse PR-A of harmonic-forge#756). Lane 1 is Claude in practice; its Codex
# slot still gets the private TMPDIR so Codex never falls back to `/tmp`.
declare -A AGENT_LANE_ADD_DIR=(
  [claude:1]="" [claude:2]="" [claude:3]=""
  [codex:1]=".cache/codex-lane-tmp/lane1 .claude/state/preclose"
  [codex:2]="@projects/.worktrees .cache/codex-lane-tmp/lane2 .cache/cymagraph"
  [codex:3]="@projects/testplan .cache/codex-lane-tmp/lane3 .cache/cymagraph"
)

# registry_add_dirs <agent:lane> -- harmonic-forge#1529: the slot's add-dirs as
# absolute paths, NUL-terminated, the one expansion both the launcher (step 4b)
# and queue_resume_args.sh use. `@projects/<sub>` is under the projects root
# `roots.py projects` prints; a plain entry is under $HOME. A `@projects/` entry
# with no root configured returns 1, naming the setting, and prints nothing.
registry_add_dirs() {
  local slot entries entry root="" have_root=0 out=()
  slot="$(registry_lookup AGENT_LANE_ADD_DIR "$1")"
  read -ra entries <<<"$slot"
  for entry in "${entries[@]}"; do
    case "$entry" in
      @projects/*)
        if [ "$have_root" = 0 ]; then
          root="$(python3 -I -E "$(dirname "$(readlink -f "${BASH_SOURCE[0]}")")/../settings/roots.py" projects)" || root=""
          have_root=1
        fi
        if [ -z "$root" ]; then
          printf '%s\n' "agent registry: $1 needs instance.toml projects_root for '$entry' -- set it (harmonic-forge#1529)" >&2
          return 1
        fi
        out+=("$root/${entry#@projects/}") ;;
      *) out+=("$HOME/$entry") ;;
    esac
  done
  [ "${#out[@]}" -eq 0 ] || printf '%s\0' "${out[@]}"
}
declare -A AGENT_LANE_SANDBOX=(
  [claude:1]="" [claude:2]="" [claude:3]=""
  [codex:1]="danger-full-access"  [codex:2]="danger-full-access"  [codex:3]="danger-full-access"
)

# AGENT_QUEUE_SANDBOX -- harmonic-forge#840, operator rulings on its preclose
# (2026-09-30) and sticky-wicket (Q2). NON-INTERACTIVE Codex stays sandboxed,
# deliberately unlike the interactive lane sessions above: exec mode has no
# interactive approval prompt, so `danger-full-access` there would be the
# approvals-and-sandbox bypass the ruling excluded. It applies to a queued
# `codex exec ... resume` (queue_resume_args.sh) AND to a lane launch whose
# passthrough carries a word in AGENT_NONINTERACTIVE_WORDS (`_cli_launch.sh`
# step 4b), which then gets this sandbox instead of AGENT_LANE_SANDBOX. Any
# such word counts, not only the first: top-level flags may precede the
# subcommand, and a false positive only adds a sandbox.
declare -A AGENT_QUEUE_SANDBOX=(
  [claude]="" [codex]="workspace-write"
)
declare -A AGENT_NONINTERACTIVE_WORDS=(
  [claude]="" [codex]="exec e review"
)

# The agents this registry knows. `--agent` is CLOSED against this list: an
# unrecognized value is a hard error, never an exec attempt (ADR-007 § 3).
LANE_AGENTS=(claude codex)

# Attributes every registered agent must define. A missing or absent-key
# attribute is a hard failure at launch, not a `:-` default -- see NC5.
_REGISTRY_REQUIRED_ATTRS=(
  AGENT_DISPLAY AGENT_VERSION_MIN AGENT_VERSION_QUALIFIED
  AGENT_ENV_PREFIX AGENT_DEFAULT_FLAG AGENT_DEFAULT_FLAG_ENV
  AGENT_DEFAULT_FLAG_VALUE AGENT_POLICY_FLAG AGENT_POLICY_CHECK
  AGENT_SYSTEM_PROMPT_FLAG
  AGENT_MODEL_FLAG AGENT_MODEL_FLAG_ENV
  AGENT_EFFORT_FLAG AGENT_EFFORT_FLAG_ENV
  AGENT_EFFORT_LEVELS AGENT_LAUNCH_REFUSED_ENV
  AGENT_SESSION_FLAGS AGENT_SESSION_DENIED AGENT_QUEUE_SANDBOX AGENT_NONINTERACTIVE_WORDS
  AGENT_NAME_FLAG AGENT_HOOK_SET AGENT_HOOKS_REFUSED_ENV AGENT_SETTINGS_ENV_ALLOWED
)

_registry_die() {
  echo "lane launcher: $*" >&2
  exit 1
}

# registry_assert_integrity -- NC5.
#
# Verified live: a missing or syntactically-broken registry file lets execution
# continue with a partially- or un-defined registry, no error, even under
# `set -euo pipefail`. Sourcing a nonexistent file is a non-fatal error under
# `set -e`, and a file that dies mid-parse leaves whatever it managed to define.
# Both produce a launcher that reads as protected and is not. So the source is
# guarded at the call site AND the result is asserted here: every registered
# agent has every required attribute DEFINED (the key exists) and, where the
# attribute is not legitimately empty, non-empty.
registry_assert_integrity() {
  local agent attr lane
  [ "${#LANE_AGENTS[@]}" -gt 0 ] \
    || _registry_die "agent registry is empty -- refusing to launch"
  for agent in "${LANE_AGENTS[@]}"; do
    for attr in "${_REGISTRY_REQUIRED_ATTRS[@]}"; do
      local -n _table="$attr"
      [ -v "_table[$agent]" ] \
        || _registry_die "agent registry incomplete: $attr[$agent] is not defined -- refusing to launch"
      unset -n _table
    done
    # These four are never legitimately empty; the flag/policy fields are.
    [ -n "${AGENT_DISPLAY[$agent]}" ] \
      || _registry_die "agent registry: AGENT_DISPLAY[$agent] is empty"
    [ -n "${AGENT_VERSION_MIN[$agent]}" ] \
      || _registry_die "agent registry: AGENT_VERSION_MIN[$agent] is empty"
    [ -n "${AGENT_VERSION_QUALIFIED[$agent]}" ] \
      || _registry_die "agent registry: AGENT_VERSION_QUALIFIED[$agent] is empty"
    [ -n "${AGENT_POLICY_CHECK[$agent]}" ] \
      || _registry_die "agent registry: AGENT_POLICY_CHECK[$agent] is empty"
    # harmonic-forge#1307: a hook set with no flag to pass it would launch the
    # session without it.
    if [ -n "${AGENT_HOOK_SET[$agent]}" ] && [ -z "${AGENT_POLICY_FLAG[$agent]}" ]; then
      _registry_die "agent registry: AGENT_HOOK_SET[$agent] is set but AGENT_POLICY_FLAG[$agent] is empty -- the set could not be passed"
    fi
    for lane in 1 2 3; do
      [ -v "AGENT_LANE_POLICY[$agent:$lane]" ] \
        || _registry_die "agent registry: no policy slot declared for $agent at lane $lane -- declare it empty rather than omitting it (harmonic-forge#322 NC7)"
      [ -v "AGENT_LANE_ADD_DIR[$agent:$lane]" ] \
        || _registry_die "agent registry: no add-dir slot declared for $agent at lane $lane -- declare it empty rather than omitting it (harmonic-forge#644)"
      [ -v "AGENT_LANE_SANDBOX[$agent:$lane]" ] \
        || _registry_die "agent registry: no sandbox slot declared for $agent at lane $lane -- declare it empty rather than omitting it (harmonic-forge#644)"
      [ -v "AGENT_MODEL_FLAG_VALUE[$agent:$lane]" ] \
        || _registry_die "agent registry: no default model declared for $agent at lane $lane -- declare it empty rather than omitting it (harmonic-forge#1325)"
      [ -v "AGENT_EFFORT_FLAG_VALUE[$agent:$lane]" ] \
        || _registry_die "agent registry: no default effort declared for $agent at lane $lane -- declare it empty rather than omitting it (harmonic-forge#1325)"
    done
  done
}

# registry_lookup <table> <key> -- hard-errors on an undefined key.
#
# There is deliberately NO `:-` fallback anywhere in this file (NC5). A default
# turns "the registry does not describe this agent" into "the agent has no
# safety flags," which is the fail-open shape ADR-007 § 7 names.
registry_lookup() {
  local table="$1" key="$2"
  local -n _t="$table"
  [ -v "_t[$key]" ] \
    || _registry_die "agent registry: no $table entry for '$key' -- refusing to launch"
  printf '%s' "${_t[$key]}"
}

# registry_is_agent <name> -- membership test against the closed list.
registry_is_agent() {
  local candidate="$1" agent
  for agent in "${LANE_AGENTS[@]}"; do
    [ "$agent" = "$candidate" ] && return 0
  done
  return 1
}

# registry_agent_for_command <command> -- resolve an agent from a command name.
#
# `LANE_CLI` is retained for aliases such as `claude-api`/`claude-pro` (ADR-007
# § 3), so resolution is by PREFIX against the closed list: `claude-api` is the
# claude agent running a wrapper binary.
#
# LANE_CLI IS CLOSED TOO, and that is a deliberate tightening beyond AC8's
# literal wording -- enumerated in lane3_safety_additions.txt's companion note
# and in this issue's completion report. Before this change, a LANE_CLI that
# matched no branch (`/usr/local/bin/someother`, say) fell through to bare
# passthrough and silently received NO policy injection and NO version floor. An
# agent-selection path that bypasses the registry is precisely the "reads as
# enforced but isn't" failure this issue exists to remove, so it errors.
# `claude`, `claude-api`, `claude-pro` and `codex` -- every form in
# actual use -- resolve unchanged.
registry_agent_for_command() {
  local command="$1" agent
  for agent in "${LANE_AGENTS[@]}"; do
    case "$command" in
      "$agent"*) printf '%s' "$agent"; return 0 ;;
    esac
  done
  return 1
}

# registry_lane_denied_tokens <agent> <lane>
#
# AC4's deny list, DERIVED from the same declaration that injects the flag --
# never maintained as a second list. If AGENT_LANE_POLICY declares a policy for
# this agent+lane, then that agent's policy flag may not be supplied, removed,
# or contradicted through passthrough args. An empty slot denies nothing,
# because there is nothing to protect.
#
# Deliberately honest about its own reach: this makes the flag un-removable at
# the LAUNCHER, which is the only enforcement point that exists (ADR-007 § 9).
# It does not make the flag a boundary the agent cannot talk past -- see
# lane3_safety_additions.txt for why Codex's `--sandbox read-only` was dropped
# rather than shipped behind a claim this mechanism cannot support.
registry_lane_denied_tokens() {
  local agent="$1" lane="$2"
  local policy flag sandbox
  policy="$(registry_lookup AGENT_LANE_POLICY "$agent:$lane")"
  if [ -n "$policy" ]; then
    flag="$(registry_lookup AGENT_POLICY_FLAG "$agent")"
    [ -n "$flag" ] && printf '%s\n' "$flag"
  fi
  # harmonic-forge#644: `--sandbox` cannot be "inject unless given" like
  # `--add-dir` below -- Codex hard-errors on a second `--sandbox`, so a
  # caller-supplied one would silently win the launcher's own instead of
  # erroring, and could widen the sandbox to `danger-full-access`. Denied
  # outright instead, same mechanism as `--admin-policy`.
  sandbox="$(registry_lookup AGENT_LANE_SANDBOX "$agent:$lane")"
  [ -n "$sandbox" ] && printf '%s\n' "--sandbox"
  # harmonic-forge#754: whatever would undo AGENT_SESSION_FLAGS, every lane.
  # `read -ra`, not an unquoted `for token in $denied`: a prefix token ends
  # in `*` and must never be glob-expanded against the cwd (harmonic-forge#756).
  local denied token
  local -a denied_tokens=()
  denied="$(registry_lookup AGENT_SESSION_DENIED "$agent")"
  read -ra denied_tokens <<<"$denied"
  for token in "${denied_tokens[@]}"; do
    printf '%s\n' "$token"
  done
  return 0
}
