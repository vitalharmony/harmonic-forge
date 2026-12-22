#!/usr/bin/env bash
# tools/lane/cross_family_call.sh -- cross-family headless call helper
# (harmonic-forge#366). Claude or Codex invokes its sibling CLI headlessly
# with a cold, self-contained brief and gets back one normalized JSON-lines
# envelope on stdout (two families since harmonic-forge#1113).
#
# Read ADR-007's "Cross-family headless calls" section before changing a
# posture mapping. Two rules are load-bearing and must never move to a
# call site:
#   1. Family order is fixed by the caller (never selectable) -- see
#      `order=(...)` below.
#   2. `read-only`, `probe` and `verify` postures map to per-family
#      boundaries inside `invoke_claude`/`invoke_codex`, never at a call site.
#
# `verify` posture is deterministic for Codex and, under the operator's F774
# ruling, Claude with an even narrower read-tools-only boundary.
# `--ignore-user-config` means the reviewer inherits NOTHING from
# `~/.codex/config.toml` -- no ambient model, no trust levels, and critically
# no `[mcp_servers.*]` (the live user config grants Gmail/Drive/Docs/Sheets/
# Slides through `workspace-mcp`, entirely unconfined by `--sandbox`).
# Removing that grant by construction, rather than by asking the reviewer not
# to use it, is the point of the posture. See the "verify posture -- what is
# and is not gated" note above `invoke_codex` before changing any flag here.
set -euo pipefail
# With CDPATH set, `cd` prints the directory, which would land in the paths below.
unset CDPATH

usage() {
  cat >&2 <<'EOF'
Usage: cross_family_call.sh --caller claude|codex --families 2 \
         --posture read-only|probe|verify --brief PATH [--cwd PATH] [--out PATH] [--issue KEY] \
         [--model sol|astra]

  --caller    which CLI is making this call (determines target order)
  --families  2 (the caller's sibling; the only value, harmonic-forge#1113)
  --posture   read-only (centralized deny boundary), probe (--yolo,
              requires --cwd), or verify (Codex or restricted Claude,
              requires --cwd)
  --brief     path to a self-contained cold-brief file (no memories, no
              conversation -- see ADR-007)
  --cwd       isolated scratch directory; required for probe and verify
  --out       atomically write the complete JSON-lines envelope to PATH
  --issue     the issue this call serves (F123 or owner/repo#N), recorded in
              the Codex thread's attribution sidecar (harmonic-forge#1188);
              absent, the calling session's latest sidecar issue is used
  --model     sol (the default) or astra: the Codex family whose latest model
              reviews, for --caller claude only (harmonic-forge#2083)
EOF
  exit 2
}

caller="" families="" posture="" brief="" cwd="" out="" issue="" model="" model_given=""
# harmonic-forge#1422 reforge pass 1: never inherit a duration the caller exported.
unset duration_ms
while [ $# -gt 0 ]; do
  case "$1" in
    --caller) caller="${2:-}"; shift 2 ;;
    --families) families="${2:-}"; shift 2 ;;
    --posture) posture="${2:-}"; shift 2 ;;
    --brief) brief="${2:-}"; shift 2 ;;
    --cwd) cwd="${2:-}"; shift 2 ;;
    --out) out="${2:-}"; shift 2 ;;
    --issue) issue="${2:-}"; shift 2 ;;
    # A bare trailing `--model` must reach its refusal below, and `shift 2`
    # with one argument left would end the script under `set -e` instead.
    --model) model_given=1; model="${2:-}"; shift; [ $# -eq 0 ] || shift ;;
    -h|--help) usage ;;
    *) echo "cross_family_call: unrecognized argument: $1" >&2; usage ;;
  esac
done

# harmonic-forge#1699 AC1: every record this call writes carries one `binding`:
# the reviewed head of `--cwd`, its absolute path, the `--issue` as typed, the
# call time and a fresh call id, so preclose_check can refuse an envelope that
# belongs to another head, issue or pass. Computed once, here; any value that
# cannot be computed is null, and nothing here fails or delays the call.
bind_cwd="" bind_head="" bind_at="" bind_id=""
if [ -n "$cwd" ] && [ -d "$cwd" ]; then
  bind_cwd="$(cd "$cwd" 2>/dev/null && pwd -P)" || bind_cwd=""
  # Bounded (harmonic-forge#1699 pass 1): a hung git is killed after 2s and
  # stamps null, so the stamp never delays the call past that. With no
  # `timeout` on PATH the lookup is skipped rather than run unbounded.
  if command -v timeout >/dev/null 2>&1; then
    bind_head="$(timeout -s KILL 2 git -C "$cwd" rev-parse --verify -q 'HEAD^{commit}' 2>/dev/null)" || bind_head=""
  fi
  [[ "$bind_head" =~ ^[0-9a-f]{40}$ ]] || bind_head=""
fi
bind_at="$(date -u +%Y-%m-%dT%H:%M:%SZ 2>/dev/null)" || bind_at=""
bind_id="$(cat /proc/sys/kernel/random/uuid 2>/dev/null)" || bind_id=""
if [ -z "$bind_id" ]; then
  bind_id="$(python3 -c 'import uuid; print(uuid.uuid4())' 2>/dev/null)" || bind_id=""
fi
# harmonic-forge#1736 AC3: the sha256 of the brief this call reads, so a
# sticky-wicket repeat verdict is bound to the brief `record` rebuilds. Null
# when it cannot be computed; argv is unchanged.
bind_brief=""
if [ -n "$brief" ] && [ -f "$brief" ] && command -v sha256sum >/dev/null 2>&1; then
  bind_brief="$(sha256sum -- "$brief" 2>/dev/null | cut -d' ' -f1)" || bind_brief=""
fi
[[ "$bind_brief" =~ ^[0-9a-f]{64}$ ]] || bind_brief=""
binding_json="$(jq -n -c --arg h "$bind_head" --arg c "$bind_cwd" --arg i "$issue" \
  --arg a "$bind_at" --arg u "$bind_id" --arg b "$bind_brief" \
  'def n: if . == "" then null else . end;
   {head_sha: ($h|n), cwd: ($c|n), issue: ($i|n), called_at: ($a|n), call_id: ($u|n),
    brief_sha256: ($b|n)}' \
  2>/dev/null)" || binding_json=""
if [ -z "$binding_json" ]; then
  # jq failed (the envelope-error path exists for exactly that case): build it
  # with printf, so a failed call's record still carries its binding. A value
  # with a control character is stamped null rather than escaped.
  bind_str() {
    if [ -z "$1" ] || [[ "$1" == *[[:cntrl:]]* ]]; then printf 'null'
    else printf '"%s"' "$(printf '%s' "$1" | sed -e 's/\\/\\\\/g' -e 's/"/\\"/g')"; fi
  }
  binding_json="$(printf '{"head_sha":%s,"cwd":%s,"issue":%s,"called_at":%s,"call_id":%s,"brief_sha256":%s}' \
    "$(bind_str "$bind_head")" "$(bind_str "$bind_cwd")" "$(bind_str "$issue")" \
    "$(bind_str "$bind_at")" "$(bind_str "$bind_id")" "$(bind_str "$bind_brief")")" || \
    binding_json='{"head_sha":null,"cwd":null,"issue":null,"called_at":null,"call_id":null,"brief_sha256":null}'
fi

# harmonic-forge#1512: the call's duration is read off a MONOTONIC clock. The
# wall clock (`date +%s%3N`, CLOCK_REALTIME) can be stepped by a time-sync
# correction inside the span: a 170 ms backward step measured 232 ms around a
# 400 ms reviewer and a step of 400 ms or more measured null, both seen in CI
# (the test `test_duration_ms_measures_the_reviewer_call`). `/proc/uptime`
# (CLOCK_BOOTTIME) is not affected by a realtime step, and `read` is a builtin,
# so there is no fork inside the span. It has a 10 ms tick, which is far below
# the seconds-to-minutes a real review takes. Prints milliseconds, or nothing
# where procfs is absent (macOS, BSD): there is no monotonic millisecond source
# there, and `date +%s%3N` fails on BSD already.
now_ms() {
  local up="" rest=""
  read -r up rest </proc/uptime 2>/dev/null || return 0
  # "12345.67" -> centiseconds with the dot stripped, then milliseconds: integer
  # arithmetic only, `10#` so a leading zero never reads as octal.
  [[ "$up" =~ ^[0-9]+\.[0-9]{2}$ ]] || return 0
  echo $(( 10#${up/./} * 10 ))
}

# `$1`, when given, is the refusal's reason, recorded as the envelope's
# `error` (harmonic-forge#1744: "no Codex model resolvable" must be readable
# from the envelope, not only from a stderr nobody reads). Escaped here, not
# with `json_escape`, which is defined below this point in the script.
process_error_line() {
  local error=null
  # harmonic-forge#2069 pass 1 finding 6: a tab, CR or newline in the reason
  # (a brief path carries one through) is escaped too, so the line stays JSON.
  # Reforge pass 1: any other control byte, and every non-ASCII byte of a reason
  # that is not UTF-8, becomes `?`.
  local reason
  reason="$(printf '%s' "${1:-}" | LC_ALL=C tr '\001-\010\013\014\016-\037\177' '?')"
  printf '%s' "$reason" | iconv -f UTF-8 -t UTF-8 >/dev/null 2>&1 ||
    reason="$(printf '%s' "$reason" | LC_ALL=C tr '\200-\377' '?')"
  [ -n "$reason" ] && error="\"$(printf '%s' "$reason" | sed -e 's/\\/\\\\/g' -e 's/"/\\"/g' \
    -e 's/\t/\\t/g' -e 's/\r/\\r/g' | awk 'NR > 1 { printf "\\n" } { printf "%s", $0 }')\""
  printf '{"status":"process-error","exit_code":2,"duration_ms":%s,"binding":%s,"error":%s}\n' \
    "${duration_ms:-null}" "${binding_json:-null}" "$error"
}

write_process_error() {
  [ -n "$out" ] || return 0
  mkdir -p "$(dirname "$out")" 2>/dev/null || return 0
  local tmp
  tmp="$(mktemp "${out}.tmp.XXXXXX" 2>/dev/null)" || return 0
  process_error_line "${1:-}" >"$tmp"
  mv -f "$tmp" "$out"
}

# harmonic-forge#2069: a call refused at preflight is filed in the
# cross-family ledger too, so every ledger reader sees it (imc_waiver's
# failed-call stop, --rebase-verdict's completeness). The ledger reads the
# envelope on stdin and `--out` is then written from the same function, so both
# hold identical bytes. The ledger write is bounded like the main one below and
# never changes the exit code, the reason line or `--out`. Both stderr lines run
# in a subshell. `script_dir` is not set yet, so the path is resolved locally.
abort_preflight() {
  ( echo "cross_family_call: $1" >&2 2>/dev/null ) || :
  local ledger_dir="" ledger_rc=0 lbrief="$brief" lissue="$issue"
  # Pass 1 finding 1: only a readable regular file is handed to the ledger as
  # the brief; anything else (a FIFO, a device, a missing path) is filed as a
  # zero-byte brief read from /dev/null, which never blocks.
  { [ -f "$lbrief" ] && [ -r "$lbrief" ]; } 2>/dev/null || lbrief=/dev/null
  # The uutils `timeout` (Ubuntu 26.04) refuses a non-UTF-8 argument, so the
  # refusal would never be filed. Such an issue is no readable key, so passing
  # none files it in the same folder; such a brief path is filed zero-byte.
  python3 -c 'import sys; sys.argv[1].encode()' "$lissue" 2>/dev/null || lissue=""
  python3 -c 'import sys; sys.argv[1].encode()' "$lbrief" 2>/dev/null || lbrief=/dev/null
  ledger_dir="$(cd "$(dirname "${BASH_SOURCE[0]}")" 2>/dev/null && pwd)" || ledger_dir=""
  # Pass 1 finding 4: `--opt=value`, so a value starting with `-` is a value.
  # The envelope goes on stdin, so no temp file exists for a signal to strand
  # (sticky-wicket PATCH 2); process_error_line is deterministic, so --out gets
  # the same bytes below.
  local -a record=(python3 "$ledger_dir/xf_ledger.py" record --envelope=/dev/stdin
                   "--brief=$lbrief" "--issue=$lissue")
  # Sticky-wicket PATCH 3: --foreground, so a child killed at the bound (it
  # ignores TERM or not) prints no bash job-status line; xf_ledger.py starts
  # no children for --foreground to miss.
  if command -v timeout >/dev/null 2>&1; then
    record=(timeout --foreground -s KILL 5 "${record[@]}")
  fi
  process_error_line "$1" | "${record[@]}" >/dev/null || ledger_rc=$?
  # In a subshell, so a stderr pipe with no reader kills only the subshell
  # (SIGPIPE) and --out is still written, as harmonic-forge#2071's line does.
  [ "$ledger_rc" -eq 0 ] || ( echo "cross_family_call: ledger not written (exit $ledger_rc)" >&2 2>/dev/null ) || :
  write_process_error "$1"
  exit 2
}

# harmonic-forge#1113: the Gemini CLI is retired (it cannot authenticate by
# OAuth or API key). Refused by name, before any other validation, so a caller
# never believes it got a three-family review when it got two.
if [ "$caller" = gemini ] || [ "$families" = 3 ]; then
  abort_preflight "Gemini CLI retired (harmonic-forge#1113): --caller gemini and --families 3 are no longer supported; use --families 2"
fi
# harmonic-forge#1807: an --issue the preclose binding check cannot normalize
# would make the envelope unusable after the call is spent, so it refuses here.
# The value is an argument to the normalizer, never code; -I keeps the shell's
# cwd off the import path, and the script's own directory is added explicitly.
# The decision is the exit code alone (0 accepted, 3 refused): nothing is
# captured, so no output of the normalizer can change it, and its stderr goes
# to this script's stderr. The refusal names the accepted forms, never the
# value, which the envelope already records as `binding.issue` through jq.
if [ -n "$issue" ]; then
  issue_dir="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
  issue_rc=0
  python3 -I -c 'import sys; sys.path.insert(0, sys.argv[1]); import xf_envelope; sys.exit(0 if xf_envelope.normalized_issue(sys.argv[2]) else 3)' \
    "$issue_dir" "$issue" >/dev/null || issue_rc=$?
  case "$issue_rc" in
    0) ;;
    3) abort_preflight "--issue is not F123 or owner/repo#N (harmonic-forge#1807)" ;;
    *) abort_preflight "the --issue check could not run (python exit $issue_rc; see stderr) (harmonic-forge#1807)" ;;
  esac
fi
case "$caller" in
  claude|codex) ;;
  *) abort_preflight "--caller must be claude or codex" ;;
esac
case "$families" in
  2) ;;
  *) abort_preflight "--families must be 2" ;;
esac
case "$posture" in
  read-only|probe|verify) ;;
  *) abort_preflight "--posture must be read-only, probe, or verify" ;;
esac
if [ -z "$brief" ] || [ ! -f "$brief" ] || [ ! -r "$brief" ] || [ ! -s "$brief" ]; then
  abort_preflight "--brief PATH must name an existing, readable, non-empty file"
fi
if [ "$posture" = probe ] || [ "$posture" = verify ]; then
  if [ -z "$cwd" ] || [ ! -d "$cwd" ]; then
    abort_preflight "--cwd PATH is required and must be an existing directory for $posture posture"
  fi
fi

# harmonic-forge#2083: --model names a family, never a version id, so the
# latest model in it always runs. It chooses the Codex reviewer only, and it
# never competes with CROSS_FAMILY_VERIFY_MODEL.
if [ -n "$model_given" ]; then
  case "$model" in
    sol|astra) ;;
    *) abort_preflight "--model must be sol or astra (harmonic-forge#2083)" ;;
  esac
  [ "$caller" != codex ] || abort_preflight "--model applies only to --caller claude: a Codex caller is reviewed by Claude (harmonic-forge#2083)"
  [ -z "${CROSS_FAMILY_VERIFY_MODEL:-}" ] || abort_preflight "--model and CROSS_FAMILY_VERIFY_MODEL are both set; use one (harmonic-forge#2083)"
fi

# Locked caller-order table (harmonic-forge#366, operator 2026-08-22).
# Never selectable by the caller. Two families remain (harmonic-forge#1113),
# so each caller has exactly one sibling.
case "$caller" in
  claude) order=(codex) ;;
  codex)  order=(claude) ;;
esac
targets=("${order[0]}")

script_dir="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"

# The Codex model is set here for every posture, never inherited from
# `~/.codex/config.toml` (`verify` passes `--ignore-user-config`, and an
# unpinned read-only or probe call ran whatever the config named). The latest
# Sol, by operator decision 2026-10-07 (harmonic-forge#939), or the latest
# Astra with `--model astra` (harmonic-forge#2083), resolved through
# tools/models/resolve_model.py, which falls back to its cached last good
# answer when the catalog lookup fails and says so on stderr
# (harmonic-forge#1744, operator D163). There is no hard-coded model: with no
# answer and no cache the call refuses before Codex runs and records why.
# Resolved only when the Codex arm can run (the caller is not codex), and at
# top level: invoke_codex runs in a backgrounded subshell, so a value set there
# never reaches the envelope. Bound first, never inside `-m "$(...)"`, where an
# exit 1 is discarded (resolve_model.py's docstring).
# CROSS_FAMILY_VERIFY_MODEL is for an operator-directed experiment, and is the
# sanctioned Astra selection for a sticky-wicket repeat fire: its production
# caller is `sticky_receipt.py record --xf`, which sets it from an in-process,
# strict `resolve_model.resolve("astra")` and runs this script itself
# (harmonic-forge#1736); the cached fallback never applies to it.
CODEX_MODEL=""
model_family="${model:-sol}"
if [ "$caller" != codex ]; then
  if [ -n "${CROSS_FAMILY_VERIFY_MODEL:-}" ]; then
    CODEX_MODEL="$CROSS_FAMILY_VERIFY_MODEL"
  else
    CODEX_MODEL="$(python3 "$script_dir/../models/resolve_model.py" "$model_family")" || CODEX_MODEL=""
  fi
  [ -n "$CODEX_MODEL" ] || abort_preflight "no Codex model resolvable: the $model_family catalog lookup failed and no last good answer is cached (harmonic-forge#1744); Codex was not run"
fi

# Appended to every brief, for every family, regardless of what the caller
# wrote (harmonic-forge#366 correction: a Codex probe brief with no explicit
# reply-shape instruction produced a fully correct plain-prose answer that
# emit_envelope's codex branch then classified invalid-report, because
# nothing told Codex to answer in the shared {summary,findings} contract.
# Baking this into the helper -- not into each brief -- means every caller
# gets a working contract even if it never thinks to ask for one).
read -r -d '' REPORT_CONTRACT <<'EOF' || true

---
Reply with ONLY a single JSON object as your final message, no prose before
or after, no markdown code fence, matching exactly this shape:
{"summary": "<one sentence>", "findings": [{"claim": "<what is wrong>", "evidence": "<the exact quoted text that proves it>"}]}
If you find nothing, reply {"summary": "no defect found", "findings": []}.
EOF

# `verify` posture's extension to the contract above (harmonic-forge#448).
#
# The base contract has nowhere to say "I checked assumption 3 and it is
# false" -- a finding carries a claim and evidence, but no verdict and no tie
# back to the specific asserted assumption under review. That is the whole
# product of a verify pass, so it gets its own key rather than being encoded
# in prose inside `summary`.
#
# It also carries the reviewer's read-only instruction, and that placement is
# load-bearing rather than tidy. Codex hooks DO NOT FIRE under
# `--ignore-user-config` (verified live -- see the note above `invoke_codex`),
# so after the operator's 2026-09-03 decision to ship that way, this prose IS
# the reviewer's entire gh-mutation boundary. A boundary that is prose only
# must at minimum exist and be applied unconditionally, so it lives in the
# helper-appended contract rather than in any individual brief -- a caller
# that forgets to write it still gets it. It is a real control in the weak
# sense that the model usually complies, and no control at all against a model
# that does not; do not describe it as gating writes.
#
# The three verdict tokens are closed, and `uncheckable` is load-bearing: a
# reviewer that cannot reach the evidence must say so rather than reason from
# the brief's own text and return `confirmed`. That failure -- well-argued
# prose that reads convincingly and is false -- is the exact thing this issue
# exists to catch, so an assumption asserted `confirmed`/`refuted` with no
# executed evidence is normalized DOWN to `uncheckable` by `emit_envelope`.
# The model cannot talk its way past that check, because the check is on the
# presence of the evidence field, not on the persuasiveness of the argument.
#
# Network posture (harmonic-forge#757): hosted web search ON, shell network
# OFF. `invoke_codex` passes codex's top-level `--search`, so the reviewer can
# retrieve and cite web pages (the tool runs on OpenAI's side; the local
# sandbox stays read-only). The shell has no network under this posture --
# measured live, `gh api` GET fails to connect even with the read-only
# network config overrides -- so the contract no longer tells the reviewer to
# run `gh` reads; GitHub state arrives via the brief's pre-executed evidence
# (harmonic-forge#648). A URL-plus-quote evidence string is non-empty, so
# `emit_envelope`'s presence check keeps it with no change.
read -r -d '' VERIFY_CONTRACT <<'EOF' || true

Additionally, the object MUST carry an "assumptions" key: one entry per
asserted assumption listed in the brief, in the same order, shaped
{"assumption": "<restated in your own words>", "verdict": "confirmed"|"refuted"|"uncheckable", "evidence": "<the exact output of a command you actually ran, the exact quoted file text you actually read, or a URL you retrieved with web search plus the exact text you quoted from it>"}
Rules for "verdict":
  confirmed  - you executed or retrieved something that proves it true.
  refuted    - you executed or retrieved something that proves it false.
  uncheckable - you could not reach the evidence from here.
"evidence" must be output you actually obtained. Do NOT reason from the
brief's own text and report "confirmed" -- if you did not run or read
something, the verdict is "uncheckable". A confirmed/refuted verdict with an
empty "evidence" will be discarded and recorded as "uncheckable".
A verbatim quote from the brief's 'Pre-executed evidence' section is executed
evidence; cite the command it came from. A web page you retrieved with web
search is executed evidence too: cite its URL and quote the exact text you
relied on. A confirmed or refuted verdict must quote text from that section,
from a command you ran yourself, or from a page you retrieved; quoting the
artifact or assumptions sections is not evidence.

You have web search but no shell network: `gh`, `curl` and similar commands
will fail to connect. GitHub and repo state reach you only through the brief's
'Pre-executed evidence' section; local reads (`git log/show/diff`, reading
files) still work.

You are a READ-ONLY reviewer. Do not mutate anything, on GitHub or on disk.
Specifically: no `gh issue close`, `gh pr merge`, `gh issue comment`, `gh api`
with a write method, no commits, pushes, branch or label changes, and no file
writes. If answering an assumption would require a mutation, the verdict is
"uncheckable"; say so rather than performing it. Report back; you are not the
actor.
EOF

read -r -d '' CLAUDE_VERIFY_CONTRACT <<'EOF' || true

You have only Read, Grep, and Glob. You have no shell, web search, MCP, or
write tools. Read the named local artifacts and quote exact text as evidence;
if an assumption requires any unavailable capability, return "uncheckable".
You are a READ-ONLY reviewer. Return only the required JSON report, including
an "assumptions" array with one verdict object for every asserted assumption
in the brief, in the same order.
EOF

prompt_text() {
  local posture="$1" brief="$2" family="${3:-}" brief_text
  # harmonic-forge#857 preclose: read the brief in an assignment, whose exit
  # status survives (a `$(cat)` inside printf's arguments did not), so an
  # unreadable brief fails the run instead of sending the contract alone.
  brief_text="$(cat "$brief")" || return 1
  # harmonic-forge#857 (sticky-wicket PATCH, INV-A): a degraded brief never
  # reaches a reviewer. An empty or whitespace-only brief would send the
  # contract alone, whose own last line invites "no defect found".
  if [ -z "${brief_text//[[:space:]]/}" ]; then
    return 1
  fi
  if [ "$posture" = verify ]; then
    if [ "$family" = claude ]; then
      printf '%s%s%s' "$brief_text" "$REPORT_CONTRACT" "$CLAUDE_VERIFY_CONTRACT"
    else
      printf '%s%s%s' "$brief_text" "$REPORT_CONTRACT" "$VERIFY_CONTRACT"
    fi
  else
    printf '%s%s' "$brief_text" "$REPORT_CONTRACT"
  fi
}

# --- per-family invocation, native stdout on fd 1, native stderr discarded ---

# harmonic-forge#857: every CLI reads the prompt from `$prompt_file` (set by
# the dispatch loop, read here from its scope) on stdin,
# never from an argument. Linux caps one argument at 128 KiB (MAX_ARG_STRLEN),
# so a brief embedding a large diff died with "Argument list too long" before
# the reviewer started. A redirected file, not a pipe: under `set -o pipefail`
# a CLI that closes stdin early would turn a finished review into exit 141.
invoke_claude() {
  local posture="$1" brief="$2" cwd="$3"
  (
    if [ -n "$cwd" ]; then cd "$cwd"; fi
    if [ "$posture" = verify ]; then
      claude -p \
        --restricted --tools "Read,Grep,Glob" --strict-mcp-config \
        --model opus \
        --no-session-persistence --output-format stream-json --verbose <"$prompt_file"
    else
      claude -p --output-format json <"$prompt_file"
    fi
  )
}

# --- verify posture: what is and is not gated (harmonic-forge#448) ---
#
# GATED BY CONSTRUCTION, verified live at implementation time (Codex v0.152.0):
#
#   * `--ignore-user-config` does not load `$CODEX_HOME/config.toml`, which is
#     where `[mcp_servers.*]` lives. The reviewer therefore has no
#     Gmail/Drive/Docs/Sheets/Slides tools at all -- not "is asked not to use
#     them". Auth still resolves via `CODEX_HOME` (the flag's own help text),
#     so this needs no credential copying.
#   * `-m` pins the model instead of inheriting whatever `config.toml` names.
#   * `--sandbox read-only` blocks filesystem writes.
#   * Dropping `config.toml` also drops its `[projects."<path>"] trust_level`
#     records, and trust is NOT re-added (harmonic-forge#1769). The non-git
#     refusal ("Not inside a trusted directory and --skip-git-repo-check was
#     not specified") comes from Codex's git-repo check, never the trust key
#     (`exec/src/lib.rs:1105`, rust-v0.175.0); `--skip-git-repo-check` below
#     clears it. A `projects."<cwd>"` key also broke on any `--cwd` holding a
#     dot (`.worktrees`): Codex 0.175.0 splits the key there and exits 1.
#     With no trust entry the reviewer loses only project-local config and
#     MCP servers, which a read-only reviewer does not need.
#
# NOT GATED -- stated plainly rather than assumed away:
#
#   * `gh` mutations. Codex hooks DO NOT FIRE under `--ignore-user-config`:
#     tested live in both discovery forms (a project-level `.codex/hooks.json`
#     and an inline `-c hooks={...}` table), with a `.*` matcher returning a
#     PreToolUse deny. Both parse -- `--strict-config` accepts the inline
#     `hooks` key and rejects unknown keys, so the shape is right -- and
#     neither executed: the probe's shell command ran unblocked in both runs.
#     The only flag that would change this is
#     `--dangerously-bypass-hook-trust`, which is not shippable in a security
#     control. So the reviewer's gh-mutation boundary is currently PROSE ONLY
#     (the brief tells it not to), and this posture must not be described as
#     gating writes to GitHub. See this issue's Ambiguity Gate.
invoke_codex() {
  local posture="$1" brief="$2" cwd="$3"
  local sandbox="read-only"
  local cd_args=() config_args=() model_args=() search_args=() env_args=()
  # harmonic-forge#483: `--skip-git-repo-check` on BOTH branches that set
  # `-C`. `codex exec` refuses to run outside a git repository, and `probe`'s
  # own contract is "an isolated scratch directory the caller creates" -- a
  # fresh scratch dir is not a repo, so every probe invocation died with
  # `Not inside a trusted directory and --skip-git-repo-check was not
  # specified` before any sandbox was applied. `read-only` never sets `-C`,
  # inherits the caller's real repo, and is why the two postures differed.
  #
  # `verify` is included deliberately, past this issue's one-posture title
  # (ratified). It sets `-C` too and fails identically on a non-repo `--cwd`
  # -- confirmed live, exit 1, same message. It works today only because its
  # callers happen to pass a lane worktree, and nothing validates that: the
  # shared `--cwd` check asserts the directory EXISTS, not that it is a repo.
  #
  # Not a trust key: trust level and the git-repo check are separate gates,
  # and only this flag clears the second. `verify` passes no trust key at all
  # (harmonic-forge#1769: a dotted `--cwd` broke the key's parsing).
  # harmonic-forge#1744: every posture runs the resolved model, never the
  # config's; `verify` also drops the user config below.
  model_args=(-m "$CODEX_MODEL")
  if [ "$posture" = probe ]; then
    sandbox="workspace-write"
    [ -n "$cwd" ] && cd_args=(-C "$cwd" --skip-git-repo-check)
    # harmonic-forge#756: `workspace-write` makes `/tmp` and `$TMPDIR`
    # writable roots, and Codex's `.git` protection then bind-mounts a tmpfs
    # at `<root>/.git` -- creating an empty `/tmp/.git` on the host for the
    # life of every command. Same two keys the lane launcher injects
    # (`_agent_registry.sh` AGENT_SESSION_FLAGS); the probe's writable root
    # is its own `--cwd` scratch dir.
    config_args=(-c sandbox_workspace_write.exclude_slash_tmp=true
                 -c sandbox_workspace_write.exclude_tmpdir_env_var=true)
    # With `/tmp` read-only, a TMPDIR left there makes every `mktemp` in the
    # probe fail (preclose finding). Point it inside the writable `--cwd`,
    # with a git ceiling so discovery stops before `$cwd/.git`.
    mkdir -p "$cwd/.tmp"
    env_args=(env TMPDIR="$cwd/.tmp" "GIT_CEILING_DIRECTORIES=$cwd/.tmp")
  elif [ "$posture" = verify ]; then
    cd_args=(-C "$cwd" --skip-git-repo-check)
    model_args=(--ignore-user-config -m "$CODEX_MODEL")
    # harmonic-forge#939 preclose: the effort is pinned, not the model's
    # default. `--ignore-user-config` drops the user's `model_reasoning_effort`,
    # and the catalog default varies by model (gpt-6.1-sol `low`, gpt-6-sol
    # `medium`), so following the latest Sol must not silently lower the
    # review's reasoning depth.
    config_args=(-c "model_reasoning_effort=\"medium\"")
    # harmonic-forge#757: hosted web search, so the reviewer can check web
    # claims. `--search` is a TOP-LEVEL flag: it must precede `exec`
    # (`codex exec --search` exits 2, "unexpected argument"). The sandbox
    # stays read-only; the search runs on OpenAI's side, not the shell.
    search_args=(--search)
  fi
  "${env_args[@]}" codex "${search_args[@]}" exec "${cd_args[@]}" "${model_args[@]}" "${config_args[@]}" \
    --sandbox "$sandbox" --json - <"$prompt_file"
}

# harmonic-forge#467: the minimum escaping the failure envelope needs, so it
# can be built without `jq` -- see the dispatch loop for why depending on `jq`
# there would defeat the fix. Backslash first, then quote, or the quote's own
# escape gets re-escaped. A literal newline in a `mktemp` path would still
# break the JSON; that is accepted rather than handled, because `mktemp` and
# `TMPDIR` do not produce one and a full escaper here would be more code than
# the failure path deserves.
json_escape() {
  printf '%s' "$1" | sed -e 's/\\/\\\\/g' -e 's/"/\\"/g'
}


# --- normalization: native output -> {family,posture,status,exit_code,report,native} ---

emit_envelope() {
  local family="$1" posture="$2" exit_code="$3" native_file="$4" stderr_file="${5:-}"

  if [ "$exit_code" -ne 0 ] || [ ! -s "$native_file" ]; then
    # harmonic-forge#483: the CLI's own error text, on the failure path ONLY.
    # A `process-error` envelope used to carry nothing but an exit code, so
    # the one line that explained it was already gone. Optional 5th argument
    # so existing callers -- including the unit tests that source this
    # function in isolation -- keep working unchanged.
    local stderr_text=""
    if [ -n "$stderr_file" ] && [ -s "$stderr_file" ]; then
      stderr_text="$(tail -c 4000 "$stderr_file")"
    fi
    # harmonic-forge#1557 (reforge): both reviewer CLIs report their own
    # failure on STDOUT as typed JSON events, where stderr may hold only an
    # unrelated warning (a Codex usage limit was read as a trust problem,
    # twice). ONE program reads the native file and emits the whole envelope,
    # so the message never passes through a shell variable or argv (#466).
    # The selection contract is the decision table posted on the issue: each
    # line is parsed on its own, and a line is an event when jq's parser
    # accepts it (V01 as amended, operator decision 2026-11-25). jq is more
    # lenient than strict JSON (it reads `01` as 1), so a line that is not
    # strict JSON but that jq accepts is used: a stated residual, since neither
    # reviewer CLI emits such lines. The LATEST event of a type is chosen first and
    # its message extracted second, so an older event never stands in; a
    # message is usable only as a non-empty string; the first 4000 code points
    # are kept. Codex: last `turn.failed` (`.error.message`, else `.error`),
    # else last `error` (`.message`). Claude: last `result` with
    # `is_error == true` (its usable `errors` joined "; ", else `.result`).
    if jq -n --arg family "$family" --arg posture "$posture" --argjson exit_code "$exit_code" \
         --arg stderr "$stderr_text" --rawfile native "$native_file" '
      def usable: if type == "string" and length > 0 then . else null end;
      [$native | split("\n")[] | (try fromjson catch null) | objects] as $events
      | (if $family == "codex" then
           ([$events[] | select(.type == "turn.failed")] | last
            | (.error | if type == "object" then (.message | usable) else null end)
              // (.error | usable))
           // ([$events[] | select(.type == "error")] | last | .message | usable)
         elif $family == "claude" then
           ([$events[] | select(.type == "result" and .is_error == true)] | last
            | ([.errors | arrays | .[] | usable | values]
               | if length > 0 then join("; ") else null end)
              // (.result | usable))
         else null end) as $message
      | {family:$family, posture:$posture, status:"process-error", exit_code:$exit_code,
         report:null, native:null, stderr:(if $stderr == "" then null else $stderr end),
         error:(if $message == null then null else $message[:4000] end)}' 2>/dev/null; then
      return
    fi
    # The program could not run (an unreadable native file): today's
    # envelope, with `error` null (harmonic-forge#467's guarantee).
    jq -n --arg family "$family" --arg posture "$posture" --argjson exit_code "$exit_code" \
      --arg stderr "$stderr_text" \
      '{family:$family, posture:$posture, status:"process-error", exit_code:$exit_code, report:null, native:null, stderr:(if $stderr == "" then null else $stderr end), error:null}'
    return
  fi

  # harmonic-forge#466: every payload below stays in a FILE and is never
  # assigned to a shell variable that later becomes an argv element. Linux
  # caps a *single* argument at MAX_ARG_STRLEN (32 pages = 131,072 bytes),
  # independently of ARG_MAX (2,097,152 here) -- so the total-argument budget
  # was never the constraint and raising it would not have helped. A
  # `read-only` review of a real codebase produces a native stream far past
  # 128 KB because the stream carries every tool call and reasoning item, not
  # just the final message: measured at 754,034 bytes on 2026-09-04, 5.75x the
  # cap. The helper broke precisely when it was doing its job.
  local native_norm text_file unfenced_file report_file report_tmp
  # harmonic-forge#857 post-verdict: inside a run these live in the per-run
  # scratch dir, so a signal mid-function (which skips the RETURN trap below)
  # still leaves nothing behind once the EXIT trap removes the dir.
  local tmp_dir="${scratch:-${TMPDIR:-/tmp}}"
  native_norm="$(mktemp -p "$tmp_dir")"; text_file="$(mktemp -p "$tmp_dir")"
  unfenced_file="$(mktemp -p "$tmp_dir")"; report_file="$(mktemp -p "$tmp_dir")"
  report_tmp="$(mktemp -p "$tmp_dir")"
  report_tmp="$(mktemp -p "$tmp_dir")"
  # Cleanup is local to this function and restores nothing, because
  # `emit_envelope` is never called from a trap-bearing subshell.
  trap 'rm -f "$native_norm" "$text_file" "$unfenced_file" "$report_file" "$report_tmp"' RETURN

  # One normalized native VALUE per family, written to disk. `jq -s '.[0]'`
  # for the single-object families is what `cat` used to produce; `jq -s '.'`
  # for Codex's JSONL is what its own `-s` already produced. Both keep the
  # `|| null` fallback the Codex branch had, extended to the other two: a
  # malformed stream now yields `native: null` rather than aborting the
  # envelope, which is strictly better than the old behaviour on that path.
  case "$family" in
    claude)
      # harmonic-forge#857 (sticky-wicket PATCH): one extractor for both
      # postures, by TYPE, never by position: the last successful `result`
      # event. `--output-format json` prints one such object and stream-json
      # prints several events; a non-success result is never a report.
      jq -s '.' "$native_file" >"$native_norm" 2>/dev/null || printf 'null\n' >"$native_norm"
      jq -rs '[.[] | select(.type == "result" and .subtype == "success")][-1].result // empty' "$native_file" >"$text_file" 2>/dev/null || : >"$text_file"
      ;;
    codex)
      jq -s '.' "$native_file" >"$native_norm" 2>/dev/null || printf 'null\n' >"$native_norm"
      jq -rs '[.[] | select(.type=="item.completed" and .item.type=="agent_message")] | last | .item.text // empty' "$native_file" >"$text_file" 2>/dev/null || : >"$text_file"
      ;;
  esac

  # Strip a markdown fence some families wrap their JSON reply in
  # (```json ... ``` or plain ``` ... ```) before parsing. `sed` reads the
  # file rather than a `printf "$text"` pipeline: `printf` is a builtin and so
  # was never itself at risk, but the AC is that no unbounded value is an argv
  # element anywhere, and a grep cannot tell a builtin from an exec.
  sed -e '/^```/d' "$text_file" >"$unfenced_file"

  local status
  if [ -s "$unfenced_file" ] && jq -c '.' "$unfenced_file" >"$report_file" 2>/dev/null \
     && jq -e 'type == "object" and (.findings | type == "array")' "$report_file" >/dev/null 2>&1; then
    status="ok"
  else
    printf 'null\n' >"$report_file"
    status="invalid-report"
  fi

  # `verify`'s per-assumption verdicts (harmonic-forge#448). Enforced here in
  # the helper, not left to the caller, for the same reason REPORT_CONTRACT is
  # appended here: a guarantee every consumer has to remember to re-apply is
  # not a guarantee. Three normalizations, all of them downgrades:
  #
  #   * a `confirmed`/`refuted` verdict whose `evidence` is missing, empty or
  #     whitespace becomes `uncheckable` -- the model asserted a check it did
  #     not show, which is precisely the confabulation this issue targets;
  #   * any verdict token outside the closed set becomes `uncheckable`;
  #   * a missing or non-array `assumptions` key under `verify` makes the
  #     whole report `invalid-report`, because a verify pass that returned no
  #     verdicts produced nothing;
  #   * harmonic-forge#757: a `confirmed`/`refuted` verdict whose `evidence`
  #     STARTS with a URL (the contract's web-evidence form) becomes
  #     `uncheckable` unless the native stream holds a completed `web_search`
  #     item. A cited page with no retrieval behind it is the same
  #     confabulation as an empty `evidence`. Anchored at the start so a
  #     command's output that merely contains a URL is not touched.
  #
  # Nothing here can upgrade a verdict, so a malformed report can only ever
  # come out weaker than the model claimed, never stronger.
  # The jq program's input is a file, not argv. These downgrades are
  # load-bearing (harmonic-forge#448, #757) and nothing here may weaken them;
  # #757 added one more downgrade, never an upgrade.
  if [ "$posture" = verify ] && [ "$status" = "ok" ]; then
    if jq -e '.assumptions | type == "array"' "$report_file" >/dev/null 2>&1; then
      local web_search_seen
      web_search_seen="$(jq -s '[.[] | select(type == "object" and .type == "item.completed" and .item.type? == "web_search")] | length > 0' \
        "$native_file" 2>/dev/null || echo false)"
      [ "$web_search_seen" = true ] || web_search_seen=false
      jq -c --argjson web "$web_search_seen" '
        .assumptions = [
          .assumptions[]
          | .evidence = (.evidence // "")
          | .verdict = (
              if (.verdict | IN("confirmed", "refuted", "uncheckable")) | not then "uncheckable"
              elif (.verdict != "uncheckable") and ((.evidence | gsub("^\\s+|\\s+$"; "")) == "") then "uncheckable"
              elif (.verdict != "uncheckable") and ($web | not) and (.evidence | test("^\\s*https?://")) then "uncheckable"
              else .verdict end
            )
        ]' "$report_file" >"$report_tmp" && mv "$report_tmp" "$report_file"
    else
      printf 'null\n' >"$report_file"
      status="invalid-report"
    fi
  fi

  # `--slurpfile` reads a file into an ARRAY of the JSON values it holds, so
  # each is indexed back out with `[0]`. Both files are guaranteed to hold
  # exactly one valid JSON value by construction above -- including the
  # literal `null` on every failure path -- so neither index can be missing.
  # The four remaining `--arg`/`--argjson` values are bounded scalars.
  jq -n --arg family "$family" --arg posture "$posture" --arg status "$status" --argjson exit_code "$exit_code" \
    --slurpfile report "$report_file" --slurpfile native "$native_norm" \
    '{family:$family, posture:$posture, status:$status, exit_code:$exit_code, report:$report[0], native:$native[0]}'
}

# --- dispatch ---
#
# harmonic-forge#467: a formatting failure must never destroy a verdict that
# was successfully produced, and must never look like a clean pass.
#
# **What actually swallows the status, corrected from the handoff.** The
# handoff assumed command substitution in this loop absorbed it. There is no
# command substitution here -- `emit_envelope` writes straight to stdout --
# and `set -e` propagates a failing envelope step out of the script correctly:
# forcing the E2BIG failure against the pre-fix script exits **126**, not 0.
# The exit 0 the incident recorded was therefore introduced OUTSIDE this
# script, by whatever the caller wrapped the invocation in; a pipe is the
# usual culprit, since a pipeline reports its last command's status unless the
# caller also sets `pipefail`.
#
# That makes the exit code the half of this fix a caller can most easily
# discard, and the stderr diagnostic and the preserved-output path the halves
# that survive it. All three are implemented; only the last two are robust to
# a caller that drops the status.
#
# The loop also no longer dies on the first bad family. Aborting mid-loop was
# its own defect: with more than one target the remaining one never ran, the
# earlier one's envelope had already been printed, and nothing in the output
# said a family was missing.
overall_status=0
preserve_dir="${CROSS_FAMILY_PRESERVE_DIR:-${TMPDIR:-/tmp}}"

# harmonic-forge#857 (sticky-wicket PATCH, INV-B): every per-run temp file lives
# in one scratch directory removed on exit. The prompt file holds the brief and,
# on verify, `tmp_out` holds the native stream quoting it, so neither may
# outlive the run. A trapped INT/TERM is forwarded to the running reviewer's
# whole process tree (bash would otherwise defer the trap until that foreground
# child returns, minutes on a real call), then exits through the EXIT trap.
scratch="$(mktemp -d 2>/dev/null)" || abort_preflight "cannot create the scratch directory"
keep_scratch=""
reviewer_pid=""
kill_tree() {
  local pid="$1" child
  for child in $(pgrep -P "$pid" 2>/dev/null); do kill_tree "$child"; done
  kill -TERM "$pid" 2>/dev/null || :
}
on_signal() {
  if [ -n "$reviewer_pid" ]; then kill_tree "$reviewer_pid"; fi
  exit "$1"
}
trap '[ -n "$keep_scratch" ] || rm -rf "$scratch"' EXIT
trap 'on_signal 130' INT
trap 'on_signal 143' TERM
result_tmp="$(mktemp -p "$scratch" 2>/dev/null)" || abort_preflight "cannot create the result file"
# harmonic-forge#1756 post-verdict finding 5: every family reads, and the
# ledger files, one snapshot of the brief taken now, so a brief changed or
# removed while a reviewer runs cannot be filed as what it read. Rerun findings
# 4 and 5: a snapshot that cannot be made, or whose bytes are not the ones the
# binding hashed, refuses the call before any reviewer runs, through
# abort_preflight (a process-error envelope at --out), never a bare set -e exit.
brief_snapshot="$(mktemp -p "$scratch" 2>/dev/null)" || abort_preflight "cannot create the brief snapshot"
cp -- "$brief" "$brief_snapshot" 2>/dev/null || abort_preflight "cannot snapshot --brief $brief"
if [ -n "$bind_brief" ]; then
  snap_sha="$(sha256sum -- "$brief_snapshot" 2>/dev/null | cut -d' ' -f1)" || snap_sha=""
  [ "$snap_sha" = "$bind_brief" ] || abort_preflight "--brief $brief changed between its binding hash and its snapshot"
fi
brief="$brief_snapshot"
prompt_file=""
for family in "${targets[@]}"; do
  tmp_out="$(mktemp -p "$scratch")"
  # harmonic-forge#483: captured here rather than discarded inside each
  # `invoke_*`. The entire diagnosis of this issue was ONE line the CLI wrote
  # to stderr and `2>/dev/null` deleted, which turned a five-second read into
  # a full reproduction pass.
  #
  # Captured, not passed through: Codex writes `Reading additional input from
  # stdin...` to stderr on every SUCCESSFUL run, so an unconditional
  # passthrough would put that noise in every envelope. It is surfaced only on
  # a non-zero exit -- see `emit_envelope`.
  #
  # Applied to every family, not only Codex. The redirect belongs at the
  # one dispatch site rather than in each function, and the hole it closes
  # is identical in each -- the same reason `verify` is fixed alongside
  # `probe` above.
  tmp_err="$(mktemp -p "$scratch")"
  # harmonic-forge#857: the prompt goes to the CLI on stdin from this file,
  # which every `invoke_*` reads as `$prompt_file` from this scope (their
  # call shape is unchanged).
  prompt_file="$(mktemp -p "$scratch")"
  prompt_text "$posture" "$brief" "$family" >"$prompt_file" ||
    abort_preflight "the prompt could not be built: --brief is unreadable or empty at dispatch; nothing to review"
  exit_code=0
  call_started="$(date -u +%Y-%m-%dT%H:%M:%SZ)"
  # harmonic-forge#1422: the call's wall-clock is measured here, around the
  # reviewer, and written into the envelope, so no caller ever types it.
  call_started_ms="$(now_ms)"
  # Run in the background and wait, so a trapped signal runs at once and is
  # forwarded (see INV-B above); the call shape of each `invoke_*` is unchanged.
  case "$family" in
    claude) invoke_claude "$posture" "$brief" "$cwd" >"$tmp_out" 2>"$tmp_err" & ;;
    codex)  invoke_codex "$posture" "$brief" "$cwd" >"$tmp_out" 2>"$tmp_err" & ;;
  esac
  reviewer_pid=$!
  wait "$reviewer_pid" || exit_code=$?
  reviewer_pid=""
  call_ended_ms="$(now_ms)"
  if [ -n "$call_started_ms" ] && [ -n "$call_ended_ms" ]; then
    duration_ms=$(( call_ended_ms - call_started_ms ))
    if [ "$duration_ms" -lt 0 ]; then
      # A monotonic source never goes back, so this reading is dishonest: record
      # none (null), never a synthetic one; preclose then treats it as a legacy
      # envelope.
      duration_ms=null
    elif [ "$duration_ms" -eq 0 ]; then
      # Both readings fell in one 10 ms tick: the call took under 10 ms, so 1 is
      # a true floor, not a guess. null here would read as a clock fault, and an
      # instant stub does land here (26 of 40 runs measured).
      duration_ms=1
    fi
  else
    # No monotonic millisecond source on this platform: say so with null.
    duration_ms=null
  fi
  rm -f "$prompt_file"
  # harmonic-forge#1188 AC8: after a successful Codex call, map its thread id
  # (the first `thread.started` event, live probe 1) to the caller's issue in
  # a sidecar keyed by that thread, dated at the call's start so every model
  # call in the rollout joins to it. Never fails the call.
  if [ "$family" = codex ] && [ "$exit_code" -eq 0 ]; then
    { thread_id="$(jq -r 'select(type == "object" and .type == "thread.started") | .thread_id' \
                     "$tmp_out" 2>/dev/null | head -n 1)"
      [ -n "$thread_id" ] && python3 "$script_dir/../telemetry/attrib.py" append \
        --session-id "$thread_id" --thread-id "$thread_id" --issue "$issue" --lane "${LANE:-}" \
        --trigger "cross-family:$posture" --ts "$call_started" \
        --parent-session-id "${CLAUDE_CODE_SESSION_ID:-}" >/dev/null 2>&1
    } || true
  fi

  # Buffered, not streamed: a half-written envelope emitted before the failure
  # would be worse than none, because it parses as truncated JSON rather than
  # failing outright. `if cmd; then` is also what suspends `set -e` for this
  # one call so the failure can be handled here instead of killing the run.
  envelope_out="$(mktemp -p "$scratch")"
  envelope_err="$(mktemp -p "$scratch")"
  if emit_envelope "$family" "$posture" "$exit_code" "$tmp_out" "$tmp_err" \
       | jq -c --arg caller "$caller" --arg target "$family" \
           --arg codex_model "$CODEX_MODEL" --argjson duration_ms "$duration_ms" \
           --argjson binding "$binding_json" \
           '. + {caller_family:$caller, target_family:$target, duration_ms:$duration_ms,
                 binding:$binding} +
            (if $target == "claude" and .posture == "verify" then
               # harmonic-forge#939: the model the run itself reports, since
               # --model opus is an alias.
               {verify_model: ([(.native // [])[]? | objects
                                | select(.type == "system" and .subtype == "init")
                                | .model][0])}
             elif $target == "codex" and .posture == "verify" then {verify_model:$codex_model}
             else {} end)' \
       >"$envelope_out" 2>"$envelope_err"; then
    cat "$envelope_out" >>"$result_tmp"
    cat "$envelope_out"
    rm -f "$tmp_out"
  else
    envelope_rc=$?
    overall_status=1
    mkdir -p "$preserve_dir"
    preserved="$preserve_dir/cross-family-${family}-${posture}-$$.native"
    cp "$tmp_out" "$preserved" 2>/dev/null || preserved="(could not preserve; original at $tmp_out)"
    {
      printf 'cross_family_call: FAILED to build the result envelope\n'
      printf '  family:   %s\n' "$family"
      printf '  posture:  %s\n' "$posture"
      printf '  failure:  envelope construction exited %s\n' "$envelope_rc"
      printf '  native output preserved at: %s\n' "$preserved"
      if [ -s "$envelope_err" ]; then
        printf '  underlying error:\n'
        sed -e 's/^/    /' "$envelope_err"
      fi
    } >&2
    # The failing family still gets a row on stdout, so a consumer reading
    # only stdout sees a family that failed rather than a family that
    # vanished. `native_preserved_at` appears ONLY here -- on a path that
    # previously emitted nothing at all, so no existing consumer can regress.
    #
    # **Built with `printf`, not `jq`, and that is the point.** The envelope
    # step just failed; the overwhelmingly likely reason is `jq` itself, as it
    # was in the incident (harmonic-forge#466). A failure envelope that
    # depended on the tool that failed would emit nothing exactly when it is
    # needed, which is this issue's entire complaint one level down. Only two
    # values are interpolated and both are escaped; `family` and `posture` are
    # closed token sets validated long before dispatch.
    failure_record="$(printf '{"family":"%s","posture":"%s","status":"envelope-error","exit_code":%s,"report":null,"native":null,"native_preserved_at":"%s","duration_ms":%s,"binding":%s}\n' \
      "$family" "$posture" "$exit_code" "$(json_escape "$preserved")" "$duration_ms" "$binding_json")"
    printf '%s' "$failure_record" >>"$result_tmp"
    printf '%s' "$failure_record"
    # `tmp_out` is deliberately NOT removed when preservation failed: the
    # message above points at it, and the incident this issue records was
    # recovered only because such a file happened to survive. Luck is now a
    # mechanism.
    case "$preserved" in
      "(could not preserve"*) keep_scratch=1 ;;
      *) rm -f "$tmp_out" ;;
    esac
  fi
  # harmonic-forge#483: `tmp_err` is cleaned up on both paths, unlike
  # `tmp_out`. Its content is already inside the envelope by the time either
  # branch finishes, so leaving it behind would preserve nothing new -- the
  # reason `tmp_out` survives a failed preservation does not apply here.
  rm -f "$envelope_out" "$envelope_err" "$tmp_err"
done

# harmonic-forge#1756 operator D13: every call's outcome and the brief it read
# go to the cross-family ledger, so --rebase-verdict sees a refuter's finding
# even when its envelope is never submitted. Bounded, and never fails the call:
# xf_ledger.py exits 0 and says on stderr when it could not write.
# Post-verdict finding 6: it runs before --out on purpose (the ledger holds the
# call before any caller can submit its envelope), bounded at 5 seconds of
# local file copies; with no `timeout` on PATH it runs unbounded rather than
# being skipped, and a kill at the bound is said on stderr.
ledger_rc=0
if command -v timeout >/dev/null 2>&1; then
  timeout -s KILL 5 python3 "$script_dir/xf_ledger.py" record --envelope "$result_tmp" \
    --brief "$brief" --issue "$issue" >/dev/null || ledger_rc=$?
else
  python3 "$script_dir/xf_ledger.py" record --envelope "$result_tmp" \
    --brief "$brief" --issue "$issue" >/dev/null || ledger_rc=$?
fi
# Rerun finding 5: the diagnostic never aborts the call, even with stderr closed.
# harmonic-forge#2071 preclose pass 1: the echo runs in a subshell, so a stderr
# pipe with no reader kills only the subshell (SIGPIPE, 141), which `|| :` absorbs.
[ "$ledger_rc" -eq 0 ] || ( echo "cross_family_call: ledger not written (exit $ledger_rc)" >&2 2>/dev/null ) || :

if [ -n "$out" ]; then
  mkdir -p "$(dirname "$out")"
  tmp_out_record="$(mktemp "${out}.tmp.XXXXXX")"
  if cp "$result_tmp" "$tmp_out_record" && mv -f "$tmp_out_record" "$out"; then
    :
  else
    rm -f "$tmp_out_record"
    write_process_error "the result envelope could not be written to --out" >"$out"
    exit 2
  fi
fi
rm -f "$result_tmp"

exit "$overall_status"
