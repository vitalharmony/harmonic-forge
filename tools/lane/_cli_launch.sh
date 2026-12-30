#!/usr/bin/env bash
# Builds `cli_args` -- the exact command each launcher hands to
# systemd-inhibit -- from the closed agent registry (harmonic-forge#322).
#
# Sourced by lane1/lane2/lane3 after _lane_args.sh has parsed the launcher's own
# options. Replaces the interim `case` over $LANE_CLI that harmonic-forge#318
# landed and ADR-007 § 3 explicitly recorded as a stopgap: an arbitrary string
# execed directly cannot reject an unknown agent, carry a version floor, or hold
# per-lane defaults.
#
# Caller contract:
#   in   LANE                    the lane number, already exported
#   in   lane_agent_requested    `--agent` value, or "" (from _lane_args.sh)
#   in   lane_passthrough        args to forward to the agent CLI
#   in   _lane_name              "lane1"/"lane2"/"lane3", for messages
#   out  cli_args                the launch command
#   out  LANE_AGENT              exported, the resolved agent name
#   out  lane_agent_display      operator-facing agent name, for AC7's --why
#
## On "immutable for the session's lifetime" (AC2)
#
# LANE and LANE_AGENT are exported here and never written again. `readonly` is
# NOT what makes them immutable -- readonly does not survive `exec`, and the
# launcher execs. What is actually true, and what the tests assert, is the
# structural property process environments already have: a child cannot alter
# its parent's environment, so the values every hook subprocess reads are fixed
# by how the session was started. That is the same mechanism 3-lane-protocol.md
# already describes for LANE. This file does not claim to enforce more than
# that, because it cannot.

_lane_launch_die() {
  echo "${_lane_name:-lane launcher}: $*" >&2
  exit 1
}

_lane_dir="$(dirname "$(readlink -f "${BASH_SOURCE[0]}")")"

# NC5: sourcing a missing or half-broken registry is NOT fatal under
# `set -euo pipefail` -- execution continues with a partially-defined registry
# and no error, which is a launcher that reads as protected and is not. Guard
# the source, then assert the result.
# shellcheck source=_agent_registry.sh
source "$_lane_dir/_agent_registry.sh" \
  || _lane_launch_die "agent registry could not be loaded from $_lane_dir/_agent_registry.sh -- refusing to launch"
registry_assert_integrity

## Agent resolution -- `--agent` and LANE_CLI are mutually exclusive (AC3)
#
# ADR-007 § 3 rejects defining a precedence: "the operator who set LANE_CLI in a
# shell profile and then typed --agent codex gets a session that ignores half
# of what they said and reports nothing. Refusing costs one error message and
# removes a class of confusion entirely."
if [ -n "$lane_agent_requested" ] && [ -n "${LANE_CLI:-}" ]; then
  _lane_launch_die "--agent and LANE_CLI cannot both be set (--agent=$lane_agent_requested, LANE_CLI=$LANE_CLI) -- they are mutually exclusive, not a precedence question (ADR-007 § 3). Unset one."
fi

if [ -n "$lane_agent_requested" ]; then
  # The closed list. An unknown --agent is a hard error and execs NOTHING.
  registry_is_agent "$lane_agent_requested" \
    || _lane_launch_die "unknown agent '$lane_agent_requested' -- the registry knows: ${LANE_AGENTS[*]}. Nothing was launched."
  _lane_agent="$lane_agent_requested"
  _lane_command="$lane_agent_requested"
else
  # LANE_CLI is retained for aliases such as claude-api/claude-pro, resolved by
  # prefix against the same closed list. A LANE_CLI matching no registered agent
  # is ALSO an error -- see registry_agent_for_command's own comment for why
  # this deliberate tightening beyond AC8's literal wording is the right call,
  # and lane3_safety_additions.txt's companion note for its enumeration.
  _lane_command="${LANE_CLI:-claude}"
  if ! _lane_agent="$(registry_agent_for_command "$_lane_command")"; then
    _lane_launch_die "LANE_CLI='$_lane_command' matches no registered agent (${LANE_AGENTS[*]}). An agent-selection path that bypasses the registry receives no per-lane policy and no version floor, so it is refused rather than silently launched unprotected. Use --agent, or a command name prefixed with a registered agent (e.g. claude-api)."
  fi
fi

# AC2. Exported alongside LANE, and never written again after this point.
export LANE_AGENT="$_lane_agent"
# harmonic-forge#1188 amendment 2 (operator option C): prompt suggestions leave
# no transcript line and were 26% of one Lane 2 day's cost (AC1), so a Claude
# Code lane runs without them and its transcripts stay the usage source.
if [ "$_lane_agent" = "claude" ]; then
  export CLAUDE_CODE_ENABLE_PROMPT_SUGGESTION=false
  # harmonic-forge#1655: Claude Code's session temp and scratchpad go to btrfs
  # /home, not the inode-capped /tmp tmpfs. A caller-set value is kept; TMPDIR
  # is untouched.
  export CLAUDE_CODE_TMPDIR="${CLAUDE_CODE_TMPDIR:-$HOME/.cache/claude-tmp}"
  mkdir -p -- "$CLAUDE_CODE_TMPDIR" \
    || _lane_launch_die "could not create CLAUDE_CODE_TMPDIR $CLAUDE_CODE_TMPDIR -- refusing to launch (harmonic-forge#1655)"
fi
lane_agent_display="$(registry_lookup AGENT_DISPLAY "$_lane_agent")"

# Codex loads hook registration when the session starts. Refuse to start a
# Codex lane while either repo lacks the merge/close/preclose gates; otherwise
# a long-lived session can retain an unguarded hook set for its whole lifetime.
# harmonic-forge#1531: the extra repos checked come from instance.toml
# `codex_hook_paths` (absent: only this checkout); an invalid value refuses.
if [ "$_lane_agent" = codex ]; then
  mapfile -d '' -t _lane_codex_extra < <(rc=0; python3 -I -E "$_lane_dir/../settings/instance.py" get codex_hook_paths || rc=$?; printf '%s\0' "$rc")
  [ "${_lane_codex_extra[-1]}" = 0 ] \
    || _lane_launch_die "instance.toml codex_hook_paths is invalid (see the reason above) -- refusing to launch (harmonic-forge#1531)"
  unset '_lane_codex_extra[-1]'
  _lane_codex_args=()
  for _p in "${_lane_codex_extra[@]}"; do _lane_codex_args+=(--path "$_p"); done
  python3 "$_lane_dir/../hooks/verify_codex_registration.py" \
    --path "$PWD/.codex/hooks.json" \
    "${_lane_codex_args[@]}" \
    || _lane_launch_die "Codex hook registration is incomplete -- refusing to start an unguarded session"
  unset _lane_codex_extra _lane_codex_args _p
fi

## AC9 -- minimum-version check
#
# Floored at the minor version, unless the floor names a patch (Claude's does,
# harmonic-forge#1645); see _agent_registry.sh's header. A malformed floor, a
# CLI that is absent, cannot report a version, or reports one below the floor
# is a hard error: today the first two produce an opaque failure from inside
# systemd-inhibit instead.
_lane_check_version() {
  local command="$1" agent="$2" floor raw detected
  floor="$(registry_lookup AGENT_VERSION_MIN "$agent")"
  # A malformed floor must never read as "not below": `[ -lt ]` on a
  # non-numeric or out-of-range operand returns 2, which an `if` reads as
  # false (#1645). Each component is capped at 9 digits, inside Bash's range.
  [[ "$floor" =~ ^[0-9]{1,9}\.[0-9]{1,9}(\.[0-9]{1,9})?$ ]] \
    || _lane_launch_die "the $agent minimum version '$floor' in tools/lane/_agent_registry.sh is not major.minor or major.minor.patch of at most 9 digits each -- refusing to launch rather than skip the check."
  command -v "$command" >/dev/null 2>&1 \
    || _lane_launch_die "'$command' is not on PATH -- cannot launch the $agent agent."
  if ! raw="$(timeout 30 "$command" --version 2>/dev/null)"; then
    _lane_launch_die "'$command --version' failed -- cannot verify the $agent minimum version ($floor). Refusing to launch rather than assuming."
  fi
  # `|| true` is load-bearing: without it, a --version output containing no
  # version at all makes the command substitution fail, and `set -e` kills the
  # launcher SILENTLY -- before reaching the explicit error below. Fail loudly
  # or the check is worse than none.
  detected="$(printf '%s' "$raw" | grep -oE '[0-9]+\.[0-9]+(\.[0-9]+)?' | head -1 || true)"
  [ -n "$detected" ] \
    || _lane_launch_die "could not parse a version out of '$command --version' (got: ${raw//$'\n'/ }) -- cannot verify the $agent minimum ($floor)."
  # Numeric major.minor comparison; the patch is compared only when the floor
  # names one (an absent detected patch reads as 0). `[ -lt ]`, never `(( ))`,
  # which reads 08/09 as octal.
  local d_major d_minor d_patch f_major f_minor f_patch
  IFS=. read -r d_major d_minor d_patch <<<"$detected"
  IFS=. read -r f_major f_minor f_patch <<<"$floor"
  if [ "$d_major" -lt "$f_major" ] \
     || { [ "$d_major" -eq "$f_major" ] && [ "$d_minor" -lt "$f_minor" ]; } \
     || { [ -n "$f_patch" ] && [ "$d_major" -eq "$f_major" ] && [ "$d_minor" -eq "$f_minor" ] \
          && [ "${d_patch:-0}" -lt "$f_patch" ]; }; then
    _lane_launch_die "$agent $detected is below the supported minimum $floor (qualified at $(registry_lookup AGENT_VERSION_QUALIFIED "$agent")). Upgrade the CLI, or amend the floor in tools/lane/_agent_registry.sh in its own issue."
  fi
}
_lane_check_version "$_lane_command" "$_lane_agent"

## AC4 -- passthrough may not remove or contradict a lane's safety flags
#
# The deny list is DERIVED from the same registry declaration that injects the
# flag (registry_lane_denied_tokens), so the two cannot drift. Rejected, not
# warned about: "an unsafe override must fail the launch, not print a warning
# and proceed" (harmonic-forge#322's dependency-lock comment).
#
# Scope, stated honestly: this makes the flag un-removable AT THE LAUNCHER,
# which ADR-007 § 9 establishes as the only enforcement point that exists. It
# does not make the flag a boundary the agent cannot reason past -- which is
# exactly why Codex's `--sandbox read-only` was dropped from this issue rather
# than shipped behind a claim the mechanism cannot support. See
# lane3_safety_additions.txt.
_lane_denied=()
while IFS= read -r _token; do
  [ -n "$_token" ] && _lane_denied+=("$_token")
done < <(registry_lane_denied_tokens "$_lane_agent" "$LANE")

# _lane_arg_denied <arg> <token> -- does one passthrough word hit one token?
#
# A token matches the word exactly or as `<token>=value`. A SHORT token (`-s`,
# `-c`, `-p`) also matches its glued form (`-sread-only`, `-ckey=v`, `-pname`),
# because clap accepts a short option's value glued on. harmonic-forge#840
# (sticky-wicket verdict): config keys are no longer parsed here at all -- a
# Codex lane refuses the whole `-c`/`-p` flag class (see AGENT_SESSION_DENIED),
# so there is no key syntax left for a caller to spell around.
_lane_arg_denied() {
  local arg="$1" token="$2"
  [ "$arg" = "$token" ] || [ "${arg%%=*}" = "$token" ] && return 0
  case "$token" in
    -[a-zA-Z])
      case "$arg" in "$token"?*) return 0 ;; esac
      ;;
  esac
  return 1
}

if [ "${#_lane_denied[@]}" -gt 0 ]; then
  for _arg in "${lane_passthrough[@]}"; do
    for _token in "${_lane_denied[@]}"; do
      if _lane_arg_denied "$_arg" "$_token"; then
        _lane_launch_die "'$_token' is supplied or excluded by the launcher for $_lane_agent at lane $LANE and cannot be set, removed, or contradicted through passthrough arguments (harmonic-forge#322 AC4, ADR-007 § 9). Nothing was launched."
      fi
    done
  done
fi

## harmonic-forge#665 -- launch-default preconditions
#
# Environment that would contradict the launcher's model/effort choice refuses
# the launch; see AGENT_LAUNCH_REFUSED_ENV in the registry for why each one.
#
# The lookup is assigned before the loop on purpose: `set -e` ignores a failing
# command substitution inside a `for` word list, which would turn a missing
# registry entry into a loop that runs zero times and a launch that proceeds.
_lane_refused_env="$(registry_lookup AGENT_LAUNCH_REFUSED_ENV "$_lane_agent")"
for _var in $_lane_refused_env; do
  if [ -n "${!_var:-}" ]; then
    _lane_launch_die "$_var is set -- it would override the lane's launch model/effort ($_lane_refused_env are refused, harmonic-forge#665). Unset it and use LANE_DEFAULT_MODEL / LANE_DEFAULT_EFFORT. Nothing was launched."
  fi
done
# Claude Code also applies a settings file's `env` block to its own process, so
# the same variables arriving that way reach the session and its hooks just the
# same. The launcher has already cd'd into the lane's worktree, so project
# settings resolve against the directory the session will start in.
#
# _lane_settings_env_hit <vars> -- prints "<VAR> in <file>" for the first of
# <vars> a settings `env` block sets, or nothing; fails if it cannot look.
# One function for both refusal tables (harmonic-forge#1307), not two copies.
_lane_settings_env_hit() {
  python3 - "$1" \
      "${CLAUDE_CONFIG_DIR:-$HOME/.claude}/settings.json" "$PWD/.claude/settings.json" \
      "$PWD/.claude/settings.local.json" /etc/claude-code/managed-settings.json <<'PY'
import json, sys
refused = sys.argv[1].split()
for path in sys.argv[2:]:
    try:
        env = json.load(open(path)).get("env") or {}
    except (OSError, ValueError, AttributeError):
        continue
    if not isinstance(env, dict):
        continue
    for name in refused:
        if str(env.get(name) or "").strip():
            print(f"{name} in {path}")
            raise SystemExit(0)
PY
}
if [ -n "$_lane_refused_env" ]; then
  _lane_settings_hit="$(_lane_settings_env_hit "$_lane_refused_env")" \
    || _lane_launch_die "could not read Claude settings files to check for $_lane_refused_env -- refusing to launch rather than assuming none are set."
  [ -z "$_lane_settings_hit" ] \
    || _lane_launch_die "$_lane_settings_hit (settings \`env\` block) would override the lane's launch model/effort ($_lane_refused_env are refused, harmonic-forge#665). Remove it. Nothing was launched."
  unset _lane_settings_hit
fi

# harmonic-forge#1307: what reaches the session must leave the Forge lane hook
# set running. Four checks, at an agent with a hook set:
#
#  1. The variables that switch hooks off, in the launcher's own environment
#     (AGENT_HOOKS_REFUSED_ENV, a name list measured from the CLI binary).
#  2. CLAUDE_CONFIG_DIR is pinned to $HOME/.claude. Set elsewhere, it relocates
#     the user settings tier, so every user-level hook stops running.
#  3. Settings `env` blocks are deny-by-default (pass 2 rescope): a project or
#     local block may set no key, and a user or managed block only the keys in
#     AGENT_SETTINGS_ENV_ALLOWED. A name list cannot cover these blocks: they
#     reach every hook process, so a `PATH` there swaps the interpreter every
#     set hook runs under. The files read are the ones the CLI reads.
#  4. XDG_CONFIG_HOME, when absolute, is pinned to $HOME/.config. Set elsewhere,
#     it relocates instance.toml, whose lane_hook_overlay declaration (and
#     #1526's forge_root) chooses the hook set (harmonic-forge#1525).
#
# What no launch check reaches, stated rather than implied (the residual):
#  - settings edits made after launch: the CLI hot-reloads `hooks` and `env`
#    from its settings files mid-session (code.claude.com/docs/en/settings);
#  - same-user writes to the forge root's tools/hooks, ~/.claude or the
#    interpreter, which the session and the branch's code can make;
#  - the root itself: HARMONIC_FORGE_ROOT or instance.toml forge_root selects
#    both the hook code every set handler runs and the sync_rules.py this
#    launcher runs before any check, for every agent. The redirect is out of
#    git's view (the checkout stays clean); the root notice line names it at
#    launch. A root removed mid-session turns every guarded handler
#    (`[ -f "$f" ] && ... || true`) into a silent no-op (harmonic-forge#1526);
#  - a branch's own code running in a gate, as the operator's user;
#  - projects with no frozen hook snapshot (only HRSE2 and harmonic-forge carry
#    one): nothing fails when a project-only deny hook leaves their settings;
#  - a same-user write of lane_hook_overlay = "none" to
#    ~/.config/harmonic-forge/instance.toml, which drops the operator overlay at
#    the next launch; every launch prints which overlay it built, on stderr
#    only (harmonic-forge#1525);
#  - a same-user write of codex_hook_paths = [] to instance.toml, which drops
#    the HRSE2 Codex gate-registration check at the next Codex launch, and a
#    Codex launch is not XDG-pinned (harmonic-forge#1531);
#  - a dangling symlink at the configured lane3_policy path, which reads as
#    "not installed": the launch proceeds without the widening policy (the
#    restrictive direction) and the notice names the path (harmonic-forge#1531);
#  - the Lane 3 policy check lstats the resolved file, its directory and the
#    manifest, not every ancestor, and lane_hookset.py re-reads both by path
#    after it: a same-user rename above them between the check and the read is
#    not closed. Pre-existing #878 posture, adversarial, against a good-faith
#    threat model; the digest re-check at the read narrows it (harmonic-forge#1531);
#  - check_worktree_busy.py reads a process whose /proc/<pid>/cwd it cannot read
#    (another uid, hidepid) as not busy, and a denied /proc listing exits 1,
#    which every caller treats as busy. Pre-existing: lane sessions run as the
#    same uid, so their cwd is readable (harmonic-forge#1531).
# The set guarantees what reaches the launch, and that its wiring cannot be
# dropped or narrowed without the snapshot test failing. It does not guarantee
# that the session's later environment leaves the hooks working.
#
# The lookup is a plain assignment, not a substitution inside `[`: `set -e`
# ignores a failing substitution there, which would skip every check below.
_lane_has_hook_set="$(registry_lookup AGENT_HOOK_SET "$_lane_agent")"
if [ -n "$_lane_has_hook_set" ]; then
  _lane_hooks_refused_env="$(registry_lookup AGENT_HOOKS_REFUSED_ENV "$_lane_agent")"
  for _var in $_lane_hooks_refused_env; do
    if [ -n "${!_var:-}" ]; then
      _lane_launch_die "$_var is set -- it disables hooks, so the lane's guards would not load ($_lane_hooks_refused_env are refused, harmonic-forge#1307). Unset it. Nothing was launched."
    fi
  done
  if [ -n "${CLAUDE_CONFIG_DIR+x}" ] && [ "${CLAUDE_CONFIG_DIR%/}" != "$HOME/.claude" ]; then
    _lane_launch_die "CLAUDE_CONFIG_DIR is set to '$CLAUDE_CONFIG_DIR' -- it relocates the user settings, so the user-level hooks would not load (only $HOME/.claude is accepted, harmonic-forge#1307). Unset it. Nothing was launched."
  fi
  # Every trailing slash goes, as config_path's Path() drops them (pass 1 of the
  # harmonic-forge#1525 reforge: `.config//` refused though it names the same file).
  _lane_xdg="${XDG_CONFIG_HOME:-}"
  while [ "${_lane_xdg%/}" != "$_lane_xdg" ]; do _lane_xdg="${_lane_xdg%/}"; done
  if [ -n "${XDG_CONFIG_HOME:-}" ] && [ "${XDG_CONFIG_HOME#/}" != "$XDG_CONFIG_HOME" ] \
      && [ "$_lane_xdg" != "$HOME/.config" ]; then
    _lane_launch_die "XDG_CONFIG_HOME is set to '$XDG_CONFIG_HOME' -- it relocates instance.toml, which declares the lane hook overlay, so the operator hooks could be dropped (only $HOME/.config is accepted, harmonic-forge#1525). Unset it. Nothing was launched."
  fi
  _lane_settings_env_allowed="$(registry_lookup AGENT_SETTINGS_ENV_ALLOWED "$_lane_agent")"
  _lane_settings_hit="$(python3 - "$_lane_settings_env_allowed" \
      "${CLAUDE_CONFIG_DIR:-$HOME/.claude}/settings.json" /etc/claude-code/managed-settings.json \
      -- "$PWD/.claude/settings.json" "$PWD/.claude/settings.local.json" <<'PY'
import json, sys
allowed = set(sys.argv[1].split())
split = sys.argv.index("--")
tiers = [(p, allowed) for p in sys.argv[2:split]] + [(p, set()) for p in sys.argv[split + 1:]]
for path, ok in tiers:
    try:
        env = json.load(open(path)).get("env")
    except (OSError, ValueError, AttributeError):
        continue
    if env is None:
        continue
    if not isinstance(env, dict):
        print(f"a non-object `env` in {path}")
        raise SystemExit(0)
    for name in sorted(set(env) - ok):
        print(f"{name} in {path}")
        raise SystemExit(0)
PY
)" || _lane_launch_die "could not read Claude settings files to check their \`env\` blocks -- refusing to launch rather than assuming they are clear."
  [ -z "$_lane_settings_hit" ] \
    || _lane_launch_die "$_lane_settings_hit (settings \`env\` block) is not allowed at a lane: it reaches every hook process, so it could switch the lane's guards off. A project or local block may set no key; a user or managed block only: ${_lane_settings_env_allowed:-none} (harmonic-forge#1307). Remove it. Nothing was launched."
  unset _lane_settings_hit _lane_settings_env_allowed _lane_hooks_refused_env
fi
unset -f _lane_settings_env_hit
unset _lane_has_hook_set

# An explicit but EMPTY --model/--effort (`--model=`, or `--model ""`) is
# treated as not given, by operator ruling 2026-09-15: it is dropped from the
# passthrough, so the lane's launch default applies. Left in,
# it would suppress the default and hand the CLI nothing.
for _table in AGENT_MODEL_FLAG AGENT_EFFORT_FLAG; do
  _flag="$(registry_lookup "$_table" "$_lane_agent")"
  [ -n "$_flag" ] || continue
  _kept=()
  _n=${#lane_passthrough[@]}
  _i=0
  while [ "$_i" -lt "$_n" ]; do
    _arg="${lane_passthrough[$_i]}"
    if [ "$_arg" = "$_flag=" ]; then
      _i=$((_i + 1))
      continue
    fi
    if [ "$_arg" = "$_flag" ] && [ $((_i + 1)) -lt "$_n" ] && [ -z "${lane_passthrough[$((_i + 1))]}" ]; then
      _i=$((_i + 2))
      continue
    fi
    _kept+=("$_arg")
    _i=$((_i + 1))
  done
  lane_passthrough=("${_kept[@]}")
done
unset _table _flag _i _n _kept

_lane_effort_env="$(registry_lookup AGENT_EFFORT_FLAG_ENV "$_lane_agent")"
if [ -n "$_lane_effort_env" ] && [ -n "${!_lane_effort_env:-}" ]; then
  _lane_effort_levels="$(registry_lookup AGENT_EFFORT_LEVELS "$_lane_agent")"
  _lane_effort_ok=0
  for _level in $_lane_effort_levels; do
    [ "${!_lane_effort_env}" = "$_level" ] && _lane_effort_ok=1
  done
  [ "$_lane_effort_ok" -eq 1 ] \
    || _lane_launch_die "$_lane_effort_env='${!_lane_effort_env}' is not an effort level ($_lane_effort_levels). Nothing was launched."
  unset _lane_effort_levels _lane_effort_ok _level
fi
unset _var _lane_effort_env _lane_refused_env

## Build the launch command
cli_args=()

# 1. The agent's env(1) prefix, if any. A `VAR=@default@` token means
#    `VAR=${VAR:-default}` -- the one substitution this field supports, so the
#    registry can stay declarative without an eval.
_lane_env_prefix="$(registry_lookup AGENT_ENV_PREFIX "$_lane_agent")"
if [ -n "$_lane_env_prefix" ]; then
  for _word in $_lane_env_prefix; do
    case "$_word" in
      *=@*@)
        _var="${_word%%=*}"
        _default="${_word#*=@}"
        _default="${_default%@}"
        cli_args+=("$_var=${!_var:-$_default}")
        ;;
      *)
        cli_args+=("$_word")
        ;;
    esac
  done
  unset _word _var _default
fi

# 2. The command itself -- the literal LANE_CLI value when an alias was used,
#    so claude-api/claude-pro still exec the wrapper rather than plain claude.
cli_args+=("$_lane_command")

# 3. The agent's launch-default flags, each unless the caller passed it
#    explicitly (spaced or `=` form, before or after a bare `--`). This is the
#    harmonic-forge#179 override affordance, retained unchanged at every lane
#    including Lane 3 (harmonic-forge#322, Lane 1 decision 3). `--model` and
#    `--effort` joined `--permission-mode` in harmonic-forge#665, and their
#    default values are per lane (harmonic-forge#1325): the optional fourth
#    argument is the value table's key. An empty resolved value injects nothing.
_lane_inject_default() {
  local flag_table="$1" env_table="$2" value_table="$3" value_key="${4:-$_lane_agent}"
  local flag env_name value arg
  flag="$(registry_lookup "$flag_table" "$_lane_agent")"
  [ -n "$flag" ] || return 0
  for arg in "${lane_passthrough[@]}"; do
    if [ "$arg" = "$flag" ] || [ "${arg%%=*}" = "$flag" ]; then
      return 0
    fi
  done
  env_name="$(registry_lookup "$env_table" "$_lane_agent")"
  value="$(registry_lookup "$value_table" "$value_key")"
  if [ -n "$env_name" ] && [ -n "${!env_name:-}" ]; then
    value="${!env_name}"
  fi
  [ -n "$value" ] || return 0
  cli_args+=("$flag" "$value")
}
_lane_inject_default AGENT_DEFAULT_FLAG AGENT_DEFAULT_FLAG_ENV AGENT_DEFAULT_FLAG_VALUE
_lane_inject_default AGENT_MODEL_FLAG AGENT_MODEL_FLAG_ENV AGENT_MODEL_FLAG_VALUE "$_lane_agent:$LANE"
_lane_inject_default AGENT_EFFORT_FLAG AGENT_EFFORT_FLAG_ENV AGENT_EFFORT_FLAG_VALUE "$_lane_agent:$LANE"
unset -f _lane_inject_default

# 3b. A brevity directive for the chat surface (hrse#1703 AC6). Comment-time
#     validation (`l1_post.py`'s lead-block/cap requirement) cannot see what a
#     lane types before it ever reaches a `--file`; this is the injection
#     point AGENT_DEFAULT_FLAG above already proves reaches every session of
#     an agent that takes one. Unconditional -- unlike the default flag, this
#     is directive content, not a mode a caller would ever want to override
#     per-invocation, so there is no passthrough-already-given check to make.
#     harmonic-forge#1306: the silence rule (R-0395) rides the same string, after
#     the directive, so it reaches every Claude lane session in every project and
#     survives /clear. One constant, citing the rule by id; no second copy of it.
_lane_silence_rule="Silence rule (R-0395): on a belt event or loop tick, report your own lane's work only. One that another lane owes ends with the final message exactly ·, with no other text, not even a line saying you are ignoring it, and a loop tick with nothing owed calls ScheduleWakeup noop:true first and writes · after its result. Work owed to your lane is yours whether it arrives as queued-for-<your lane> or as a comment-watch line. Answer what the operator asks in a message, and keep the lines the belt skill and R-0375 require."
_lane_system_prompt_flag="$(registry_lookup AGENT_SYSTEM_PROMPT_FLAG "$_lane_agent")"
if [ -n "$_lane_system_prompt_flag" ]; then
  cli_args+=("$_lane_system_prompt_flag" \
    "Lead every posted lane artifact (handoff, ready-for-l3, rework, spec, gate-result, sweep, AE) with its required one-line summary fields before any evidence, per hrse#1703 -- l1_post.py/post_lane_discussion.py refuse a post that buries them or that lets the lead itself run past 1,200 bytes. Compose it correctly the first time. MCP tools such as mcp__claude-in-chrome__* may be deferred (names only until loaded): load them with ToolSearch(\"select:<names>\") before concluding a tool is unavailable, and never report a browser or tool as unavailable from a names-only listing. $_lane_silence_rule")
fi
unset _lane_system_prompt_flag _lane_silence_rule

# 4. The lane's policy file, if the registry declares one for this agent+lane.
#
#    hrse#362 AC5, corrected against live behavior: a CLI need not fail
#    closed on a missing or invalid policy file -- a since-retired CLI
#    (harmonic-forge#1113) did not; verified live
#    2026-08-28, both a nonexistent path and syntactically broken TOML print
#    only a stderr warning (`[ADMIN] Policy file error in ...`) and the session
#    starts anyway, completely unprotected under --yolo. A caller not watching
#    stderr -- exactly this launcher's own non-interactive shape -- would never
#    notice. So fail-closed is enforced HERE, at the one place that can still
#    refuse to launch at all. Carried forward from harmonic-forge#362 as a
#    registry-declared precondition rather than an agent special case (NC8).
#
#    harmonic-forge#1307: the policy is no longer appended here. Its checks all
#    still run here, but what reaches the CLI is spliced in at THIS argv
#    position after the rules pull (end of file): at every Claude lane, one
#    `--settings` value holding the Forge lane hook set merged with the policy.
#    The index and the recorded path are assigned outside the `if`, so a lane
#    with no policy still has both (Lane 1 change 5).
_lane_settings_at=${#cli_args[@]}
_lane_policy_path=""
_lane_policy_flag=""
_lane_policy_file="$(registry_lookup AGENT_LANE_POLICY "$_lane_agent:$LANE")"
# harmonic-forge#1531: `@instance:<key>` is resolved from instance.toml; an
# absent key means no policy (the launch proceeds without one, #878's safe
# direction, with a notice), an invalid one refuses. The owner and
# immutability checks below still apply to whatever path it names.
case "$_lane_policy_file" in
  @instance:*)
    _lane_policy_key="${_lane_policy_file#@instance:}"
    mapfile -d '' -t _lane_policy_vals < <(rc=0; python3 -I -E "$_lane_dir/../settings/instance.py" get "$_lane_policy_key" || rc=$?; printf '%s\0' "$rc")
    [ "${_lane_policy_vals[-1]}" = 0 ] \
      || _lane_launch_die "instance.toml $_lane_policy_key is invalid (see the reason above) -- refusing to launch (harmonic-forge#1531)"
    _lane_policy_file="${_lane_policy_vals[0]:-}"
    [ "${#_lane_policy_vals[@]}" -gt 1 ] || _lane_policy_file=""
    # An absent key is a state of its own, so it says so (sticky-wicket PATCH 2).
    [ -n "$_lane_policy_file" ] \
      || printf '%s\n' "lane${LANE}: instance.toml sets no $_lane_policy_key -- launching without a Lane ${LANE} policy; production runs will prompt (harmonic-forge#1531)." >&2
    unset _lane_policy_key _lane_policy_vals ;;
esac
if [ -n "$_lane_policy_file" ]; then
  _lane_policy_flag="$(registry_lookup AGENT_POLICY_FLAG "$_lane_agent")"
  [ -n "$_lane_policy_flag" ] \
    || _lane_launch_die "agent registry: $_lane_agent declares a lane-$LANE policy but no AGENT_POLICY_FLAG -- refusing to launch a policy that cannot be passed."
  case "$_lane_policy_file" in
    /*) _lane_policy_path="$_lane_policy_file" ;;
    *)  _lane_policy_path="$_lane_dir/policies/$_lane_policy_file" ;;
  esac
  case "$(registry_lookup AGENT_POLICY_CHECK "$_lane_agent")" in
    toml)
      [ -f "$_lane_policy_path" ] \
        || _lane_launch_die "policy file missing: $_lane_policy_path -- refusing to launch an unprotected $lane_agent_display session (harmonic-forge#362)"
      # python3/tomllib is a load-bearing runtime dependency of the launcher
      # path itself, not an optional nicety -- named explicitly because this is
      # the one script that must work before anything else does.
      python3 -c "import sys,tomllib; tomllib.load(open(sys.argv[1],'rb'))" "$_lane_policy_path" 2>/dev/null \
        || _lane_launch_die "policy file is not valid TOML: $_lane_policy_path -- refusing to launch an unprotected $lane_agent_display session (harmonic-forge#362)"
      ;;
    json-immutable)
      # harmonic-forge#878 sticky-wicket PATCH: a WIDENING policy. Absent means
      # not installed yet -- launch without it (the classifier keeps prompting,
      # the safe direction). Present means it must be immutable to this uid.
      if [ ! -e "$_lane_policy_path" ]; then
        printf '%s\n' "lane3: Lane 3 policy not installed at $_lane_policy_path -- launching without it; production runs will prompt (harmonic-forge#878)." >&2
        _lane_policy_file=""
      else
        _lane_policy_owner="$(registry_lookup AGENT_POLICY_REQUIRED_OWNER "$_lane_agent")"
        # Explicit exits, never `assert` (PYTHONOPTIMIZE would delete them), and
        # -I -E so no environment variable can change what this check runs
        # (sticky-wicket PATCH 2, item 6). The installed policy's digest must
        # also equal the root-owned manifest's policy_sha256 (item 8).
        #
        # harmonic-forge#1531 (sticky-wicket PATCH 2): the path is user-chosen
        # (instance.toml), so it is resolved first and every check runs on the
        # resolved file, its directory and the manifest beside it, and the
        # launch then reads the policy from the resolved path. A root-owned
        # system symlink (Silverblue's /usr/local) is followed, not refused.
        # What this delivers, exactly:
        #  - directories above the resolved one are not checked (residual G:
        #    the same-user rename item in the residual list above);
        #  - a symlink as the final component is accepted, and checked as the
        #    file it resolves to;
        #  - the manifest is found beside the resolved target, never beside
        #    the configured path;
        #  - unlike hrse_gate_run._root_tool (HRSE2 hrse_gate_run.py:107-109),
        #    the link itself need not be root-owned: the path is user input.
        # One state refuses a valid-looking install the installer never
        # produces: a root-owned link into another directory whose target
        # directory lacks the manifest. Each refusal names the failing hop on
        # stderr; stdout carries only the resolved path.
        _lane_policy_real="$(python3 -I -E - "$_lane_policy_path" "$_lane_policy_owner" <<'PYCHECK'
import hashlib, json, os, stat, sys
path, owner = sys.argv[1], int(sys.argv[2])


def refuse(reason):
    print(f"lane3: {reason}", file=sys.stderr)
    sys.exit(1)


real = os.path.realpath(path)
manifest = os.path.join(os.path.dirname(real), "manifest.json")
for hop in (real, os.path.dirname(real), manifest):
    try:
        st = os.lstat(hop)
    except OSError as exc:
        refuse(f"{hop} cannot be checked ({exc.strerror or exc})")
    if stat.S_ISLNK(st.st_mode) or st.st_uid != owner or st.st_mode & (stat.S_IWGRP | stat.S_IWOTH):
        refuse(f"{hop} must be owned by uid {owner}, not a symlink, not group/other-writable "
               f"(it is uid {st.st_uid}, {stat.filemode(st.st_mode)})")
try:
    with open(real, "rb") as fh:
        data = fh.read()
    policy = json.loads(data)
except Exception as exc:
    refuse(f"{real} does not parse as JSON ({exc})")
if not isinstance(policy, dict):
    refuse(f"{real} is not a JSON object")
try:
    with open(manifest) as fh:
        expected = json.load(fh).get("policy_sha256")
except Exception as exc:
    refuse(f"{manifest} does not parse as a JSON object ({exc})")
digest = hashlib.sha256(data).hexdigest()
if not expected or digest != expected:
    refuse(f"{real} has sha256 {digest}, which does not match the policy_sha256 of {manifest} ({expected!r})")
print(real)
PYCHECK
)" || _lane_launch_die "Lane 3 policy refused (reason above): $_lane_policy_path -- refusing to launch $lane_agent_display with a policy the agent could have widened (harmonic-forge#878, #1531)"
        _lane_policy_path="$_lane_policy_real"
        unset _lane_policy_owner _lane_policy_real
      fi
      ;;
    json)
      # harmonic-forge#878: same fail-closed shape as `toml`. A Claude
      # `--settings` path that is missing or unparseable must refuse the launch
      # rather than start a session whose policy silently did not load.
      [ -f "$_lane_policy_path" ] \
        || _lane_launch_die "policy file missing: $_lane_policy_path -- refusing to launch $lane_agent_display without its lane-$LANE policy (harmonic-forge#878)"
      python3 -c "import json,sys; d=json.load(open(sys.argv[1])); assert isinstance(d, dict)" "$_lane_policy_path" 2>/dev/null \
        || _lane_launch_die "policy file is not a valid JSON object: $_lane_policy_path -- refusing to launch $lane_agent_display without its lane-$LANE policy (harmonic-forge#878)"
      ;;
    none)
      : # declared: this agent's policy needs no precondition check
      ;;
    *)
      _lane_launch_die "agent registry: unknown AGENT_POLICY_CHECK '$(registry_lookup AGENT_POLICY_CHECK "$_lane_agent")' for $_lane_agent"
      ;;
  esac
  # json-immutable clears _lane_policy_file when the widening policy is not
  # installed: launch without it rather than inject a path that does not exist.
  # The recorded path is keyed on _lane_policy_file for that reason.
  [ -n "$_lane_policy_file" ] || _lane_policy_path=""
fi

# 4b. The lane's sandbox/add-dir grant, if the registry declares one for this
#     agent+lane (harmonic-forge#644). Injected before passthrough so a
#     `resume`/`exec` subcommand supplied as the caller's own argument still
#     receives it (`codex --sandbox workspace-write --add-dir <testplan>
#     resume --last`) -- the same reasoning AGENT_DEFAULT_FLAG already relies
#     on in step 3. `--add-dir` is injected unconditionally (Codex accepts
#     repeated `--add-dir` with no conflict, verified live) so a caller's own
#     `--add-dir` still applies alongside it; `--sandbox` is never
#     conditionally injected here at all -- a caller-supplied one is refused
#     outright by the AC4 deny check above, so this always fires.
_lane_sandbox="$(registry_lookup AGENT_LANE_SANDBOX "$_lane_agent:$LANE")"
# harmonic-forge#840 (operator ruling Q2): non-interactive Codex has no
# approval prompt, so a passthrough carrying `exec`/`review` gets the
# non-interactive sandbox instead of the lane's own.
for _word in $(registry_lookup AGENT_NONINTERACTIVE_WORDS "$_lane_agent"); do
  for _arg in "${lane_passthrough[@]}"; do
    if [ "$_arg" = "$_word" ]; then
      _lane_sandbox="$(registry_lookup AGENT_QUEUE_SANDBOX "$_lane_agent")"
      break 2
    fi
  done
done
if [ -n "$_lane_sandbox" ]; then
  cli_args+=("--sandbox" "$_lane_sandbox")
fi
unset _lane_sandbox
#
#     harmonic-forge#756: the slot is a space-separated LIST relative to $HOME.
#     Each directory is created first (Codex refuses an `--add-dir` that does
#     not exist), then granted. For Codex, TMPDIR is pointed at the lane's
#     private temp root -- one of those add-dirs -- because
#     AGENT_SESSION_FLAGS removes `/tmp` and `$TMPDIR` as writable roots; a
#     TMPDIR left at `/tmp` would make every `mktemp` in the session fail.
#     Claude keeps the caller's TMPDIR untouched; its own temp root is
#     CLAUDE_CODE_TMPDIR, set with LANE_AGENT above (harmonic-forge#1655).
#     harmonic-forge#1529: `registry_add_dirs` expands `@projects/` entries
#     under instance.toml `projects_root`; unset refuses the launch.
_lane_add_dir=""
_lane_add_dirs=()
mapfile -d '' -t _lane_add_dirs < <(rc=0; registry_add_dirs "$_lane_agent:$LANE" || rc=$?; printf '%s\0' "$rc")
_lane_add_status="${_lane_add_dirs[-1]}"
unset '_lane_add_dirs[-1]'
[ "$_lane_add_status" = 0 ] \
  || _lane_launch_die "the lane add-dirs could not be resolved (see the reason above) -- refusing to launch (harmonic-forge#1529)"
for _d in "${_lane_add_dirs[@]}"; do
  mkdir -p "$_d" \
    || _lane_launch_die "could not create the lane add-dir $_d -- refusing to launch (harmonic-forge#756)"
  cli_args+=("--add-dir" "$_d")
done
unset _lane_add_status
if [ "$_lane_agent" = codex ]; then
  export TMPDIR="$HOME/.cache/codex-lane-tmp/lane$LANE"
  # TMPDIR is itself a writable root now, so Codex mounts its empty `.git`
  # protection there too (preclose finding). The ceiling stops every `git`
  # discovery from a `mktemp` dir before it reaches `$TMPDIR/.git`.
  export GIT_CEILING_DIRECTORIES="$TMPDIR${GIT_CEILING_DIRECTORIES:+:$GIT_CEILING_DIRECTORIES}"
  mkdir -p "$TMPDIR" \
    || _lane_launch_die "could not create the Codex lane TMPDIR $TMPDIR -- refusing to launch (harmonic-forge#756)"
fi
unset _lane_add_dir _lane_add_dirs _d

# 4c. The agent's session flags, at every lane (harmonic-forge#754). For Codex
#     this is `--no-daemon`: without it the TUI runs every tool command, hook
#     and MCP server inside a shared app-server daemon that never saw LANE, so
#     every LANE-keyed guard is silently off. Unconditional, before passthrough
#     so an `exec`/`resume` subcommand still receives it, and un-removable: the
#     AC4 deny check above already refused any AGENT_SESSION_DENIED token.
_lane_session_flags="$(registry_lookup AGENT_SESSION_FLAGS "$_lane_agent")"
for _word in $_lane_session_flags; do
  cli_args+=("$_word")
done
unset _lane_session_flags _word

# 4c-bis. The route-floor mod (harmonic-forge#1250). It only ever raises a Lane 2
#     request to the issue's floor model, and `model_tier_gate.py` stays the
#     enforcement. A missing mod refuses the launch rather than quietly losing
#     the floor. LANE_ROUTE_MOD tells the hooks the mod is loaded, so an agent with
#     no mod must not inherit it.
_lane_plugin_flag="$(registry_lookup AGENT_PLUGIN_DIR_FLAG "$_lane_agent")"
if [ -n "$_lane_plugin_flag" ]; then
  [ -f "$_lane_dir/../routing/mod/.claude-plugin/plugin.json" ] \
    || _lane_launch_die "route mod missing: $_lane_dir/../routing/mod -- refusing to launch"
  cli_args+=("$_lane_plugin_flag" "$_lane_dir/../routing/mod")
  export LANE_ROUTE_MOD=1
else
  unset LANE_ROUTE_MOD
fi
unset _lane_plugin_flag

# 4d. The session name (harmonic-forge#1014): the lane's LANE_LABEL from
#     _lane_identity.sh, before the passthrough. A caller's own --name/-n wins.
[ -z "${LANE_LABEL_NOTE:-}" ] || echo "$LANE_LABEL_NOTE" >&2
_lane_name_flag="$(registry_lookup AGENT_NAME_FLAG "$_lane_agent")"
if [ -n "$_lane_name_flag" ] && [ -n "${LANE_LABEL:-}" ]; then
  _lane_has_name=0
  for _arg in "${lane_passthrough[@]}"; do
    case "$_arg" in --name|--name=*|-n) _lane_has_name=1 ;; esac
  done
  [ "$_lane_has_name" = 1 ] || cli_args+=("$_lane_name_flag" "$LANE_LABEL")
  unset _lane_has_name
fi
unset _lane_name_flag

# 5. The caller's own arguments, last.
cli_args+=("${lane_passthrough[@]}")

# _lane_agent, _lane_dir and the step-4 settings variables stay set: the
# settings are built after the rules pull below (harmonic-forge#1307).
unset _lane_command _lane_env_prefix _lane_policy_file _lane_denied _token _arg

## The forge root, then sync_rules.py --pull -- before the final exec
# (harmonic-forge#1526, #651): both live in _lane_forge_root.sh.
source "$_lane_dir/_lane_forge_root.sh" \
  || _lane_launch_die "the forge root step could not be loaded from $_lane_dir/_lane_forge_root.sh -- refusing to launch"

## The lane's settings -- after the rules pull (harmonic-forge#1307)
#
# Built here, not in step 4: the pull above can change tools/hooks/ and, when
# the root is the launcher checkout, tools/lane/lane_hooks.json (under a
# redirect it pulls the root's scripts, not the set, which stays $_lane_dir's).
# Spliced back at step 4's argv position, so it still precedes the passthrough.
#
# At every Claude lane the value is ONE inline JSON object, never a path: the
# flag is single-valued, so the Lane 3 policy must be merged into it, and a
# session that can edit the forge root cannot change the settings its own
# launch was given. `lane_hookset.py build` re-reads the policy's bytes once and
# checks them against the root-owned manifest's policy_sha256 before merging.
# It refuses a missing, empty or schema-invalid set, and Claude Code itself
# would only drop a bad entry with a warning and start, so the refusal is here.
_lane_hook_set="$(registry_lookup AGENT_HOOK_SET "$_lane_agent")"
if [ -n "$_lane_hook_set" ]; then
  _lane_build=(python3 -I -E "$_lane_dir/lane_hookset.py" build --set "$_lane_view_set" --forge-root "$_lane_forge_root"
               --forge-root-source "$_lane_forge_root_source" --forge-root-as-written "$_lane_forge_root_written")
  if [ -n "$_lane_policy_path" ]; then
    _lane_build+=(--policy "$_lane_policy_path" --manifest "$(dirname "$_lane_policy_path")/manifest.json")
  fi
  _lane_settings_value="$("${_lane_build[@]}")" \
    || _lane_launch_die "the lane hook set $_lane_dir/$_lane_hook_set could not be built (see the reason above; an undeclared lane_hook_overlay in instance.toml refuses, harmonic-forge#1525) -- refusing to start a session with no guards (harmonic-forge#1307). Nothing was launched."
  [ -n "$_lane_settings_value" ] \
    || _lane_launch_die "the lane hook set $_lane_dir/$_lane_hook_set built to nothing -- refusing to start a session with no guards (harmonic-forge#1307). Nothing was launched."
  cli_args=("${cli_args[@]:0:$_lane_settings_at}"
            "$(registry_lookup AGENT_POLICY_FLAG "$_lane_agent")" "$_lane_settings_value"
            "${cli_args[@]:$_lane_settings_at}")
elif [ -n "$_lane_policy_path" ]; then
  # An agent with no hook set: the policy path alone, exactly as before #1307.
  cli_args=("${cli_args[@]:0:$_lane_settings_at}"
            "$_lane_policy_flag" "$_lane_policy_path"
            "${cli_args[@]:$_lane_settings_at}")
fi
unset _lane_hook_set _lane_build _lane_settings_value _lane_settings_at _lane_policy_path \
      _lane_policy_flag _lane_agent _lane_dir _lane_forge_root _lane_forge_root_source _lane_view_set _lane_forge_root_written
