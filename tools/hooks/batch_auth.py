#!/usr/bin/env python3
"""BATCH-authorization: the sole gate for `gh issue close`/`gh pr merge`
(harmonic-forge#336, reforged after Lane 3's live gate FAIL; multi-target
state shape added in harmonic-forge#356 gap 2).

## Why this reforge exists

The original design layered `batch_gate.py`'s `allow` decision *under* a
static `permissions.ask` rule (`Bash(gh issue close *)` / `Bash(gh pr merge
*)` in `~/.claude/settings.json`), on the assumption a `PreToolUse` hook's
`allow` could suppress that static rule. It cannot: per Claude Code's own
documented permission precedence (`deny > ask > allow`, no hook exception --
https://code.claude.com/docs/en/permissions.md), the static `ask` rule
always wins regardless of what any hook returns. Lane 3's live gate proved
this exactly: `decide()`'s predecessor matched and flipped the state file to
`consumed: true`, and the operator was still prompted. 56 passing unit tests
were all correct and all beside the point -- they tested state-file logic in
isolation, which was never the broken part.

## The only supported shape

`permissions.ask` no longer carries `gh issue close *` / `gh pr merge *` at
all. `decide()` (via `batch_gate.py`) is now the **sole, full-time decision**
for those two command classes, on every invocation -- not a supplementary
bypass layer for BATCH-covered commands only:

- Live, matching authorization -> `"allow"`.
- No live, matching authorization -> `"ask"`, explicitly. Silence would now
  mean "nothing objects," which the harness's normal fallback resolves
  toward `allow` -- the opposite of the previous safe default (always
  prompt unless a static rule explicitly permitted it). Preserving that
  safe default is now this module's own responsibility, not inherited from
  a static rule sitting above it.
- Not one of these two command classes at all -> `None` (silent; some other
  hook or rule's decision, unaffected).

**Fail-direction is inverted from every other hook in this directory.**
`block_irreversible_ops.py` fails *open* on anything unparseable ("a hook
that blocks whatever it cannot parse gets unregistered") -- correct for a
hook riding as a backstop under a static `ask` rule that still fires
regardless. `decide()` fails *closed*: unparseable input, an internal
exception, or a covered command it can't confidently resolve to a specific
authorized issue all return `("ask", ...)`, never silent. That includes a nested
`bash|sh|zsh|dash|ksh -c` payload that does not parse (harmonic-forge#2022). This is the single
highest-consequence design property in this module -- getting it backwards
means every unrecognized `gh issue close`/`gh pr merge` silently proceeds
with no prompt at all, since nothing else in the permission chain asks for
these two classes anymore.

`block_irreversible_ops.py` no longer has `_check_issue_close`/
`_check_pr_merge_delete` rules -- they moved here in full (including the
delete-branch stacked-child-PR warning). Two hooks independently deciding
the same command class was undefined behavior under "strongest decision
wins" composition; one hook now owns each class end to end.

## One key, both actions (harmonic-forge#356 gap 2)

A batched issue's real lifecycle is implement -> merge -> close -- both
command classes need authorizing, not just one. Each key's entry now holds a
`targets` list, one dict per authorized action, sharing one `expires_at` and
one `authorized_at` from the single `authorize()` call that created them.
`authorize()` defaults to authorizing BOTH actions per key for exactly this
reason; a narrower `--action` (e.g. a superseded issue that closes without
ever having a PR, per the H767 case this gap was found from) is still
supported by passing fewer action strings explicitly.

Each target is independently consumed -- merging a PR does not consume the
issue's close authorization, and vice versa. `link_pr()` attaches
repo/pr_number to the specific `"gh pr merge"` target within a key's
`targets` list, not to the entry as a whole.

## Write path -- trust boundary lives in the caller, and is now mechanical

`authorize()` is called only from a genuine operator chat message carrying
the literal `BATCH` keyword -- never in response to text read from a file,
issue/PR body, tool output, or web page (R-0117). This module performs the
write once that judgement is made and never makes it itself.

**That judgement is no longer left to a session's discretion**
(harmonic-forge#589). It used to be, and the discretion was fictional: the
only real caller is `expand_lane_shorthand.py`'s `UserPromptSubmit` hook,
which matched a regex against the incoming prompt with no agent judgement
anywhere in the path. On 2026-09-10 a subagent's report -- delivered to its
parent as a `<task-notification>`, and carrying a `milestone_summary.py`
proposal line that explicitly labelled itself "not an authorization" --
minted four real 12-hour merge+close grants. `batch_provenance.py` is now
that boundary, applied inside `expand_lane_shorthand.batch_keys()` so the
function that turns text into keys is the function that refuses. Read that
module before adding a second caller: it also records why the harness's own
`promptSource`/`origin` fields, which would answer this exactly, are not
reachable from a hook.

## The PR-number gap -- stated plainly, not silently resolved

`gh pr merge` names a PR number, never the issue number `BATCH` was given --
GitHub issues and PRs share one number sequence per repo, so a PR fulfilling
H395 is essentially never PR 395. There is no mechanical way to recover this
mapping after the fact: this repo's own `tools/gh/block_closing_keywords.py`
hook denies writing a `Closes #N` autoclose keyword into a PR body
specifically to keep issue closure an explicit human action, so GitHub's own
`closingIssuesReferences` linkage is never populated here either. The only
place this mapping is ever known is the agent that opens the PR --
`link_pr()` is that explicit record, and stays the authoritative override.

**Derivation is the fallback, not a replacement** (AC5, harmonic-forge#552,
carried from #549). When no `link_pr` record names the PR, `decide()` reads the
two carriers this house's PRs always populate -- the head branch
(`l1/h1757-...`, `feat/1754-...`) and the title's `(repo#N)` suffix -- and uses
the issue they agree on. It resolves a mapping that already exists; it never
invents a grant. Three fail-closed directions are explicit and tested:
unparseable carriers, carriers that disagree, and a derived key with no live
authorization all return `("ask", ...)`. A missed `link_pr()` call now usually
costs nothing, and in every case it can still only cost one Ask prompt --
never a wrongly-granted merge.

## `authorize()` and the command it authorizes must be in SEPARATE tool calls

`PreToolUse` hooks evaluate a submitted Bash command's *entire* text once,
before any of it executes. A multi-line tool call that bundles `authorize`
and the now-authorized `gh issue close`/`gh pr merge` together (e.g. two
shell lines in one Bash tool invocation) gets evaluated as a whole *before
the authorize line has run* -- `decide()` sees no live entry yet, correctly
asks, and the authorize line then executes anyway as the script continues,
leaving an unconsumed entry behind it. Confirmed live, harmonic-forge#356:
identical `authorize` + `close` sequences differed only in whether they were
one tool call or two, and only the two-call form went through silently.
Not a bug in `decide()` -- a structural fact about hook evaluation timing.
Always issue `authorize` (and `link_pr()`) as their own tool call, with the
authorized command as a separate, later one.

## The one allowed close: an IMC key's verified R-0415 close (harmonic-forge#1933)

`decide()` asks on every `gh issue close` except one: the canonical
`gh issue close <N> --repo <owner/repo> [--reason completed]`, alone, for a key
whose live IMC waiver and every R-0415 precondition `_imc_close_verified` reads
true. BATCH alone never opens it, and no path returns `deny`; the strict close
shim and the preclose, phase and data-migration hooks still run after an allow,
and their deny wins. The check reads that labels, receipts and SHAs exist and
match, not that the work is correct (operator Q16). Residuals, operator-accepted:

- (a) a same-user process can forge the IMC receipt and BATCH state files and
  get an allowed close (Q12);
- (b) an unlinked cross-repo half is invisible to the merged-green check (Q12);
- (c) R-0461's post-merge production step or post-deploy AC read is not
  machine-checked (no issue field declares one), so it stays Lane 1's
  discipline, written into R-0415 (Q2, 2026-12-14);
- (d) the deploy check cannot see a newly registered hook that still needs a
  session restart (R-0369);
- (e) the merged-green check reads only the key's BATCH merge slots, so a
  same-repo PR merged through the operator's prompt rather than the grant is
  not checked (Q7, issue comment 7720248824);
- (f) the shared `gate_ci` judge does not limit the merge SHA's runs to push
  events on main (Q8, same comment; fix filed as harmonic-forge#1945).
"""

from __future__ import annotations

import contextlib
import errno
import fcntl
import hashlib
import json
import os
import re
import subprocess
import sys
import tempfile
import time
from datetime import datetime, timedelta, timezone
from pathlib import Path

from hook_identity import slot_env as _slot_env  # noqa: E402

sys.path.insert(0, str(Path(__file__).resolve().parent))
from shell_parse import PLAIN, command_segments, strict_segments, strip_invocation_prefix  # noqa: E402
import gh_argv_adapters as A  # noqa: E402

STATE_PATH = Path.home() / ".claude" / "state" / "batch-authorized.json"
#: BATCH exists for UNATTENDED batches, and the default was 2.0 -- a
#: supervised-run TTL on a feature whose whole reason for existing is running
#: while nobody is watching. The operator stepped away "a few hours" and came
#: back to a stalled lane; even a correctly-issued authorization would have
#: expired mid-run and produced the identical symptom (harmonic-forge#502).
#:
#: 12 hours: long enough that no plausible batch outlives it, short enough that
#: a forgotten grant does not sit live for days. It is not derived from batch
#: size on purpose -- a size-derived TTL would be a second thing to get wrong,
#: and the failure mode of "too short" is the one that actually bit.
DEFAULT_TTL_HOURS = 12.0
# harmonic-forge#612: BATCH grants no `gh issue close`. A batched issue
# closes by an explicit close command after its merge; a PR body never
# carries a closing keyword (`tools/gh/block_closing_keywords.py` denies one
# unconditionally since harmonic-forge#911). `"gh issue close"` is refused
# outright if ever passed as an explicit `--action` (AC1: no code path in
# this module authorizes it, not merely "not the default").
DEFAULT_ACTIONS = ("gh pr merge",)
CLOSE_ACTION_REMOVED = "gh issue close"

#: AC1 disposition (harmonic-forge#567): a GRACE WINDOW past expiry, not the
#: house's usual count-based cap (`lane3_audit.py`'s `MAX_RECORDS`,
#: `gate_ci.py`'s `CARRIER_CACHE_MAX`). A count-based cap is denominated in
#: CALLS to authorize()/top_up() -- under a busy batch day a revoked or
#: expired entry could be evicted within hours of being marked, which is
#: exactly the "not an audit property" failure AC6 names. A time-based window
#: keeps the EXPIRED diagnostic (and a revoke's marker, AC4/AC6) readable for
#: a fixed, predictable period regardless of how many OTHER keys get
#: authorized in the meantime -- the two are decoupled on purpose.
#:
#: 7 days: comfortably spans the normal "what happened to that grant" review
#: window (the incident that filed this issue was noticed at 18 days of
#: totally unbounded growth -- a week is a small fraction of that and still
#: bounds the file), while ensuring the file no longer grows without limit.
PRUNE_GRACE_HOURS = 24.0 * 7

# harmonic-forge#369: the read -> live-entry-check -> consume/write sequence
# in decide()/authorize()/link_pr() was an unlocked read-modify-write --
# concurrent consumption could lose a flag and make a one-shot grant
# reusable. Sub-second and non-blocking by design: this hook must never
# wedge a lane over its own lock contention (the same fail-*closed* posture
# as the rest of this module -- a lock that can't be acquired promptly means
# `ask`, not a hang and not a silent skip of the guard).
_LOCK_TIMEOUT_SECONDS = 0.4
_LOCK_POLL_SECONDS = 0.02


class StateLockTimeout(Exception):
    """Raised when the state-file lock can't be acquired within the budget.
    Callers must treat this the same as any other decide()-time failure:
    fail toward `ask`, never toward a silent allow or a hang."""


@contextlib.contextmanager
def _locked_state(state_path: Path):
    """Exclusive advisory lock on `state_path`'s own `.lock` sibling, held
    only across the read -> check -> write sequence -- never across a
    subprocess call or any I/O beyond the state file itself (module
    docstring). Non-blocking with a short poll/timeout rather than a
    blocking `flock()`: a stuck holder must produce a fast `ask`, not a
    hung hook."""
    lock_path = state_path.with_name(state_path.name + ".lock")
    lock_path.parent.mkdir(parents=True, exist_ok=True)
    fd = os.open(str(lock_path), os.O_CREAT | os.O_RDWR, 0o644)
    try:
        deadline = time.monotonic() + _LOCK_TIMEOUT_SECONDS
        while True:
            try:
                fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
                break
            except OSError as exc:
                if exc.errno not in (errno.EACCES, errno.EAGAIN):
                    raise
                if time.monotonic() >= deadline:
                    raise StateLockTimeout(
                        f"could not acquire lock on {lock_path} within "
                        f"{_LOCK_TIMEOUT_SECONDS}s"
                    ) from None
                time.sleep(_LOCK_POLL_SECONDS)
        try:
            yield
        finally:
            fcntl.flock(fd, fcntl.LOCK_UN)
    finally:
        os.close(fd)

# vitalharmony/hrse -> "H", etc. DERIVED from projects.toml, not restated
# (harmonic-forge#605 preclose finding): this was the third independent copy of
# the prefix map, and no test tied it to either of the other two. Onboarding
# openclaw showed the cost -- `O` reached the manifest and lane-shorthand.md
# while this map and the belt's regex kept their own answer, so `BATCH O12`
# would have resolved against a stale table silently.
#
# rules/lane-shorthand.md remains CANONICAL for what a prefix means; the
# manifest is checked against it (see manifest.check_prefix_agreement), and this
# reads the manifest so all three agree by construction rather than by review.
#
# Every onboarded repo is included, whatever its account (harmonic-forge#820). This used to
# exclude the other account's prefixes so BATCH authorization could never cross an account
# boundary, which made `BATCH K12` authorize nothing and say nothing. The boundary is now
# enforced where it belongs: every `gh` call for a repo runs as THAT repo's own slot
# (harmonic-forge#804), so a key for a kenekted repo can only ever act as harmonicarchitect.
# Pass `account` to restrict the map to one account.
# harmonic-forge#1596: an unreadable or invalid manifest maps NO repo (a fallback table
# granted the operator's keys on an adopter's machine); `REPO_PREFIXES_ERROR` says why.
REPO_PREFIXES_ERROR: str | None = None


def _repo_prefixes(account: str | None = None) -> dict[str, str]:
    global REPO_PREFIXES_ERROR  # noqa: PLW0603 — the reason a BATCH refusal names
    try:
        sys.path.insert(0, str(Path(__file__).resolve().parent.parent / "onboard"))
        import manifest as _manifest  # noqa: PLC0415 — optional, see below
        return {p.repo: p.prefix for p in _manifest.load()
                if p.repo and (account is None or (p.account or account) == account)}
    except Exception as exc:  # noqa: BLE001 — fail closed: no repo is a BATCH key
        REPO_PREFIXES_ERROR = f"{type(exc).__name__}: {exc}"
        return {}


REPO_PREFIXES = _repo_prefixes()

ISSUE_KEY = re.compile(r"^([A-Za-z])(\d+)$")

ASK_ISSUE_CLOSE = (
    "Closing an issue directly. This always requires an explicit human "
    "close -- Lane 3's gate or the operator's instruction, never an "
    "agent's own judgement, and BATCH no longer authorizes this command "
    "at all (harmonic-forge#612). A batched issue closes by this explicit "
    "command after its merge, never by a closing keyword in a PR body "
    "(harmonic-forge#911)."
)
#: harmonic-forge#1933: the one close `decide()` allows (R-0415).
ALLOW_IMC_CLOSE = ("IMC close verified (R-0415): waiver live, preclose-inspected, merged green, "
                   "deployed, close comment posted")


def _now() -> datetime:
    return datetime.now(timezone.utc)


def _load(state_path: Path | None = None) -> dict:
    """`state_path` defaults dynamically to the current `STATE_PATH` module
    global, resolved at call time rather than bound at def time -- a `Path
    = STATE_PATH` default would freeze the value the moment this module is
    first imported, so a test (or any caller) patching `batch_auth.STATE_PATH`
    afterward would silently have no effect."""
    if state_path is None:
        state_path = STATE_PATH
    try:
        return json.loads(state_path.read_text(encoding="utf-8"))
    except (FileNotFoundError, json.JSONDecodeError, OSError):
        return {}


def _save(state: dict, state_path: Path | None = None) -> None:
    """Temp-file + atomic replace (harmonic-forge#369) -- a reader (this
    module's own `_load`, or an operator `cat`) can never observe a partial
    write, and a crash mid-write leaves the prior state intact rather than a
    truncated/corrupt file."""
    if state_path is None:
        state_path = STATE_PATH
    state_path.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp_name = tempfile.mkstemp(
        dir=str(state_path.parent), prefix=state_path.name + ".", suffix=".tmp"
    )
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as handle:
            json.dump(state, handle, indent=2, sort_keys=True)
        os.replace(tmp_name, state_path)
    except BaseException:
        with contextlib.suppress(OSError):
            os.unlink(tmp_name)
        raise


def _command_hash(command: str) -> str:
    return hashlib.sha256(command.encode("utf-8")).hexdigest()


def issue_key(repo: str, number: str | int) -> str | None:
    """`vitalharmony/hrse`, 395 -> `H395`. None if the repo has no prefix.

    `REPO_PREFIXES` keys are lowercased (`manifest.normalize_repo`), but
    `repo` here can arrive from a CLI flag or `gh pr` output in its real,
    possibly-mixed-case slug -- every repo mapped before LeasePAL-ML
    (harmonic-forge#800) happened to be all-lowercase, so an exact-match
    lookup never surfaced this. Fails closed (a false deny, never a bypass),
    but made the whole BATCH path unusable for a mixed-case repo's prefix.
    """
    prefix = REPO_PREFIXES.get(repo.strip().lower())
    return f"{prefix}{number}" if prefix else None


def _new_target(action: str) -> dict:
    return {"action": action, "consumed": False, "consumed_by": None, "repo": None, "pr_number": None}


def _check_actions(actions) -> None:
    """The action-list rules `authorize()` and `top_up()` share."""
    if isinstance(actions, str):
        # A bare string is technically iterable -- silently producing one
        # single-character garbage target per letter is far worse than a
        # loud, immediate TypeError. Caught live while fixing this exact
        # module's own test suite for harmonic-forge#356.
        raise TypeError(f"actions must be a list of strings, not a bare string: {actions!r}")
    if not actions:
        raise ValueError("authorize() requires at least one action")
    if CLOSE_ACTION_REMOVED in actions:
        raise ValueError(
            f"{CLOSE_ACTION_REMOVED!r} is no longer an authorizable action "
            "(harmonic-forge#612) -- a batched issue closes by an explicit "
            "close command after its merge, never by a closing keyword in a "
            "PR body (harmonic-forge#911)"
        )


def _fresh_entry(raw_key: str, now: datetime, expires: datetime, actions,
                 session_id: str | None) -> tuple[str, dict]:
    """One new grant entry. Written by `authorize()` and, for a key that is
    not live, by `top_up()` inside the same lock that decided it was fresh
    (harmonic-forge#1063 preclose: deciding under one lock and writing under a
    second let two near-simultaneous mints replace each other, dropping the
    first session from `session_ids`)."""
    key = raw_key.upper()
    if not ISSUE_KEY.match(key):
        raise ValueError(f"not a valid issue key: {raw_key!r}")
    entry = {
        "authorized_at": now.isoformat(),
        "expires_at": expires.isoformat(),
        "targets": [_new_target(action) for action in actions],
    }
    # harmonic-forge#1063: the session whose prompt minted the grant. No
    # session, no field: an unscoped entry holds every session at Stop,
    # exactly as before (block_batch_stop.live_pending).
    if session_id:
        entry["session_ids"] = [session_id]
    return key, entry


def _prune(state: dict, now: datetime) -> dict:
    """Drop entries expired more than `PRUNE_GRACE_HOURS` ago (AC1).

    Called only from `authorize()`/`top_up()`/`prune_now()` (harmonic-forge#1124),
    inside the `_locked_state` lock they already hold -- never from `_save()`, never as a separate sweep
    (AC2). A live entry is never a candidate: liveness is checked first and
    unconditionally, so AC3 holds regardless of how the grace window is
    tuned. An entry whose `expires_at` cannot be parsed is kept rather than
    dropped -- this function fails toward retention, never toward deletion,
    the same fail-closed posture as the rest of this module.
    """
    cutoff = now - timedelta(hours=PRUNE_GRACE_HOURS)
    kept: dict = {}
    for key, entry in state.items():
        if _entry_live(entry, now):
            kept[key] = entry
            continue
        try:
            expires = datetime.fromisoformat(entry["expires_at"])
            stale = expires < cutoff
        except (KeyError, TypeError, ValueError):
            # Unparseable, OR a timezone-naive value that parses but cannot
            # be compared against the (aware) cutoff -- both fail toward
            # retention, matching `_entry_live`'s posture just above.
            kept[key] = entry
            continue
        if not stale:
            kept[key] = entry
    dropped = [{"key": k, **v} for k, v in state.items() if k not in kept and isinstance(v, dict)]
    if dropped and _archive_pruned(dropped) != len(dropped):
        # harmonic-forge#826: an entry is removed only once the archive holds
        # it. A telemetry failure keeps everything -- the same fail-toward-
        # retention posture as the unparseable-expiry branch above.
        return dict(state)
    return kept


def _archive_pruned(entries: list[dict]) -> int:
    """Archive pruned BATCH entries by their key's repo; 0 means keep them.

    Called inside `_locked_state`, so it stays one memoized registry lookup
    and one gzip append per origin -- no network, no subprocess."""
    try:
        telemetry = str(Path(__file__).resolve().parent.parent / "telemetry")
        if telemetry not in sys.path:
            sys.path.insert(0, telemetry)
        import archive  # noqa: PLC0415
    except Exception:
        return 0
    return archive.archive_by_origin(
        "batch-authorized", entries, None,
        origin_of=lambda e: archive.origin_for_key(e.get("key")))


def _all_revoked(entry: dict) -> bool:
    """Every target was revoked by `revoke()` (harmonic-forge#1145)."""
    targets = entry.get("targets") or []
    return bool(targets) and all(
        str(t.get("consumed_by") or "").startswith("revoked-") for t in targets)


def top_up(
    keys: list[str],
    actions: list[str] | tuple[str, ...] = DEFAULT_ACTIONS,
    ttl_hours: float = DEFAULT_TTL_HOURS,
    state_path: Path | None = None,
    session_id: str | None = None,
    rearm_revoked: bool = False,
    rearmed: list[str] | None = None,
) -> list[str]:
    """Extend a live grant instead of replacing it; authorize fresh keys.

    harmonic-forge#1145: with `rearm_revoked`, a live entry whose EVERY target
    was revoked (`consumed_by` starting `revoked-`, written only by `revoke()`)
    is replaced by a fresh grant and its key appended to `rearmed`. Only the
    operator-prompt hook passes it; the `top-up` CLI and every other caller
    keep "a live key's targets are never rewritten". A target spent on a real
    merge never qualifies, so a mixed entry is extended, not re-armed.

    **`authorize()` REPLACES an entry outright**, resetting consumption and
    wiping every recorded `link_pr` mapping. That was safe while its only
    caller was a deliberate CLI invocation. It is not safe now that a chat
    message creates grants: a mid-batch "keep going on the BATCH F495, F497
    work" is encouragement, not a new grant, and replacing on it silently
    made an already-spent single-use CLOSE re-usable and sent every linked PR
    back to Ask on its next merge -- the prompt-storm this issue removes.

    So: a key with a LIVE entry has its expiry extended and its targets left
    exactly as they are. A key with no entry, or an expired one, is authorized
    normally. Returns the keys that were newly authorized, so the caller can
    say which is which rather than claiming success for both.

    harmonic-forge#1063: `session_id` is the authorizing prompt's session.
    A re-mention of a live, session-scoped key from another session adds that
    session to `session_ids` -- both now own the hold. A live LEGACY entry
    (no `session_ids`) is left global: scoping it now would silently release
    every other session that was relying on today's behavior.
    """
    _check_actions(actions)
    actual_path = STATE_PATH if state_path is None else state_path
    fresh: list[str] = []
    with _locked_state(actual_path):
        state = _load(state_path)
        now = _now()
        state = _prune(state, now)
        expires = now + timedelta(hours=ttl_hours)
        for raw_key in keys:
            key = raw_key.upper()
            entry = state.get(key)
            if entry is not None and _entry_live(entry, now) and rearm_revoked \
                    and _all_revoked(entry):
                owners = entry.get("session_ids")
                key, state[key] = _fresh_entry(raw_key, now, expires, actions, session_id)
                if isinstance(owners, list):
                    merged = list(dict.fromkeys([*owners, *(state[key].get("session_ids") or [])]))
                    state[key]["session_ids"] = merged
                if rearmed is not None:
                    rearmed.append(key)
                continue
            if entry is not None and _entry_live(entry, now):
                entry["expires_at"] = expires.isoformat()
                owners = entry.get("session_ids")
                if session_id and isinstance(owners, list) and owners \
                        and session_id not in owners:
                    owners.append(session_id)
                continue
            # Written here, under the lock that found it fresh, never by a
            # second authorize() call (harmonic-forge#1063 preclose pass 1).
            key, state[key] = _fresh_entry(raw_key, now, expires, actions, session_id)
            fresh.append(key)
        _save(state, state_path)
    return fresh


def authorize(
    keys: list[str],
    actions: list[str] | tuple[str, ...] = DEFAULT_ACTIONS,
    ttl_hours: float = DEFAULT_TTL_HOURS,
    state_path: Path | None = None,
    session_id: str | None = None,
) -> None:
    """Write one fresh entry per issue key, one target per action (default:
    both merge and close -- harmonic-forge#356 gap 2). See module docstring
    -- the caller is responsible for having verified this came from a
    genuine operator chat message, not fetched content.

    A repeat call for an already-authorized key REPLACES its entry outright
    (fresh targets, any prior consumption reset) -- a new BATCH grant is a
    new grant, not a merge with whatever was there before.
    """
    _check_actions(actions)
    actual_path = STATE_PATH if state_path is None else state_path
    with _locked_state(actual_path):
        state = _load(state_path)
        now = _now()
        state = _prune(state, now)
        expires = now + timedelta(hours=ttl_hours)
        for raw_key in keys:
            key, state[key] = _fresh_entry(raw_key, now, expires, actions, session_id)
        _save(state, state_path)


#: harmonic-forge#1124: the real state file, named once so a test process can
#: never prune it through a default argument.
_REAL_STATE_PATH = Path.home() / ".claude" / "state" / "batch-authorized.json"


def prune_now(state_path: Path | None = None, now: datetime | None = None) -> int:
    """AC5 (harmonic-forge#1124): prune off the BATCH line -- `_load`,
    `_prune`, `_save` (only if changed) under `_locked_state`. Returns the
    number of entries dropped; a busy lock skips one prune (returns 0)."""
    actual_path = STATE_PATH if state_path is None else state_path
    under_test = "unittest" in sys.modules or os.environ.get("HARMONIC_FORGE_TESTING") == "1"
    try:
        if under_test and actual_path.resolve() == _REAL_STATE_PATH.resolve():
            return 0
    except OSError:
        return 0
    moment = now or _now()
    dropped = 0
    try:
        with _locked_state(actual_path):
            state = _load(actual_path)
            kept = _prune(state, moment)
            dropped = len(state) - len(kept)
            if dropped:
                _save(kept, actual_path)
    except StateLockTimeout:
        return 0
    return dropped


_ORIGIN_SLUG = re.compile(r"github\.com(?::\d+)?[:/]+([^/]+)/([^/]+?)(?:\.git)?/?$",
                          re.IGNORECASE)


def _hook_seconds_left() -> float:
    """What is left of the one PreToolUse time budget (harmonic-forge#1178
    sticky-wicket PATCH): every subprocess the hook runs before deciding draws
    on `_HOOK_T0 + CI_READ_BUDGET_S`, so no single read can outlast Codex's
    10 s batch_gate timeout, which would let the merge through unjudged."""
    return max(0.0, _HOOK_T0 + CI_READ_BUDGET_S - time.monotonic())


def cwd_repo(cwd: str | None, runner=subprocess.run) -> str | None:
    """`owner/repo` of the checkout at `cwd`, from `git remote get-url origin`
    (the repo a bare `gh issue close N` acts on), parsed as
    `check_receipt.repo_slug` parses remotes. None when unresolvable."""
    if not cwd:
        return None
    left = _hook_seconds_left()
    if left <= 0:
        return None
    try:
        found = runner(["git", "-C", cwd, "remote", "get-url", "origin"],
                       capture_output=True, text=True, check=False, timeout=left)
    except (OSError, subprocess.SubprocessError):
        return None
    if getattr(found, "returncode", 1) != 0:
        return None
    match = _ORIGIN_SLUG.search((found.stdout or "").strip())
    return f"{match.group(1)}/{match.group(2)}" if match else None


def closed_keys(command: str, cwd: str | None = None,
                runner=subprocess.run) -> list[tuple[str, str, int]]:
    """harmonic-forge#1124 AC2: `(key, repo, number)` for every home-repo
    (harmonic-forge#1596) issue-close segment in `command` (`classify_issue_close`'s grammar). A
    bare `gh issue close N` resolves its repo from `cwd`'s origin, as gh
    does; unresolvable still skips. No lock, no network: the caller confirms
    the close landed."""
    try:
        segments = command_segments(command)
    except ValueError:
        return []
    found: list[tuple[str, str, int]] = []
    resolved: list[str | None] = []
    for raw in segments:
        tokens = strip_invocation_prefix(raw)
        info = classify_issue_close(tokens)
        if info is None:
            continue
        repo, number = info
        # Advisory: retiring a waiver matches no grant
        # (`_advisory_repo_target`). AMBIGUOUS skips; cwd only when no repo
        # flag is present.
        named = _advisory_repo_target(tokens)
        if named is AMBIGUOUS:
            continue
        repo = named
        # A `--hostname` close targets another host, which cwd cannot name.
        if repo is None and number and not any(t.startswith("--hostname") for t in tokens):
            if not resolved:
                resolved.append(cwd_repo(cwd, runner))
            repo = resolved[0]
        import manifest_scope  # noqa: PLC0415 — tools/onboard, on the path _repo_prefixes set
        if not repo or not number or manifest_scope.home_project(repo) is None:
            continue
        key = issue_key(repo, number)
        if key:
            found.append((key, repo, int(number)))
    return found


def has_close_or_merge(command: str) -> bool:
    """Whether any segment is an issue close or a PR merge -- the commands
    after which `batch_consume.py` prunes (harmonic-forge#1124 AC5)."""
    try:
        segments = command_segments(command)
    except ValueError:
        return False
    for raw in segments:
        tokens = strip_invocation_prefix(raw)
        if classify_issue_close(tokens) is not None or classify_pr_merge(tokens) is not None:
            return True
    return False


def link_pr(key: str, repo: str, pr_number: int, state_path: Path | None = None) -> None:
    """Record which PR fulfils a BATCH-authorized issue's merge target, once
    opened. See the module docstring's PR-number-gap section for why this
    call is the only place this mapping can ever be recorded.

    F611 preclose finding: the TTY refusal used to live only in `_cli()`'s
    `link-pr` dispatch, so a direct `import batch_auth; batch_auth.link_pr(...)`
    Bash call -- no CLI, no pty -- reached this function ungated and minted
    the exact binding the gate exists to refuse. The check now lives here,
    matching `expand_lane_shorthand.py`'s own precedent: the function that
    performs the mint is the function that refuses, not one of its callers.
    """
    _require_tty("link_pr")
    actual_path = STATE_PATH if state_path is None else state_path
    with _locked_state(actual_path):
        state = _load(state_path)
        key = key.upper()
        entry = state.get(key)
        if entry is None:
            raise ValueError(f"no authorization entry for {key!r} -- authorize it first")
        merges = [t for t in entry.get("targets", [])
                  if "merge" in t.get("action", "").lower()]
        if not merges:
            raise ValueError(f"{key!r} was not authorized for a merge action -- authorize it with --action 'gh pr merge' first")

        # Already linked to THIS pr on a slot that can still be USED?
        # Idempotent, so a re-run is free.
        #
        # AC4 (harmonic-forge#552): keyed on (repo, pr_number), REGARDLESS of
        # `consumed`. At most one merge target per distinct pair, ever.
        #
        # The `not target.get("consumed")` clause that stood here was added by
        # harmonic-forge#549 to route around dead slots — slots marked consumed
        # by a merge that never ran. Now that consumption is truthful (it
        # happens in batch_consume.py, only after the action is confirmed to
        # have landed), `consumed` means the merge HAPPENED, and skipping such
        # a slot would make re-linking an already-merged PR allocate a
        # duplicate. #552 requires this clause removed in the same change that
        # fixes consumption — not before, not after.
        #
        # Allocation itself stays: #502 AC8's cross-repo reason is sound, and a
        # NEW (repo, pr_number) pair still allocates. What was wrong was the
        # trigger, not the mechanism — with untruthful consumption every dead
        # slot looked like "no slot available", which is how F544 reached four
        # targets for one PR. Two live targets for one pair is the tell.
        for target in merges:
            if (target.get("repo") == repo
                    and target.get("pr_number") == pr_number):
                return

        # An unlinked, unconsumed slot takes it.
        target = next((t for t in merges
                       if not t.get("consumed") and t.get("pr_number") is None), None)

        # harmonic-forge#502 AC8: otherwise ALLOCATE one. `authorize` grants a
        # single merge target per key, but a CROSS-REPO issue needs one per
        # repo -- harmonic-forge#497 needed two (the forge tool and the hrse
        # mise wiring), the first consumed the only slot, and the second merge
        # correctly fell closed to Ask. Of the five issues in that batch, two
        # were two-repo; it is the standard shape for a forge tool called from
        # hrse's mise.toml, so a one-merge grant is wrong for roughly half the
        # tooling backlog.
        #
        # Allocating here rather than at `authorize` time is deliberate: the
        # number of repos an issue touches is not knowable when the operator
        # types BATCH, and it IS knowable the moment a PR is opened. The close
        # target stays single-use -- a close is irreversible and happens once.
        if target is None:
            template = merges[0]
            target = {"action": template.get("action", "gh pr merge"),
                      "consumed": False, "consumed_by": None,
                      "pr_number": None, "repo": None}
            entry.setdefault("targets", []).append(target)

        target["repo"] = repo
        target["pr_number"] = pr_number
        _save(state, state_path)


def revoke(keys: list[str], state_path: Path | None = None) -> list[str]:
    """Stand down one or more keys without a hand-written file edit (AC4).

    Marks every unconsumed target `consumed: True`,
    `consumed_by: "revoked-<ISO timestamp>"` -- it never deletes the entry or
    any target, so the state never reads as though a merge or close actually
    happened. `decide()`'s existing "already CONSUMED" branch then fires on
    any later attempt against a revoked target, same as a real consumption.

    A no-op, not an error, on a key that does not exist (never creates one)
    or whose targets are all already consumed (AC5) -- standing down a batch
    that mostly landed is the normal case, not an exceptional one.

    Returns the keys that were actually changed.
    """
    actual_path = STATE_PATH if state_path is None else state_path
    changed: list[str] = []
    with _locked_state(actual_path):
        state = _load(state_path)
        now = _now()
        marker = f"revoked-{now.isoformat()}"
        for raw_key in keys:
            key = raw_key.upper()
            entry = state.get(key)
            if entry is None:
                continue
            did_change = False
            for target in entry.get("targets", []):
                if not target.get("consumed"):
                    target["consumed"] = True
                    target["consumed_by"] = marker
                    did_change = True
            if did_change:
                changed.append(key)
        if changed:
            _save(state, state_path)
    return changed


def _entry_live(entry: dict, now: datetime) -> bool:
    try:
        expires = datetime.fromisoformat(entry["expires_at"])
        return now < expires
    except (KeyError, TypeError, ValueError):
        # harmonic-forge#567 preclose finding: a timezone-NAIVE `expires_at`
        # (a hand-written entry, or one of the ten zero-target entries the
        # issue's own measurement found in the live file) parses fine but
        # raises TypeError on comparison against `now` (aware). That used to
        # escape uncaught from `_prune()` inside `authorize()`/`top_up()`'s
        # lock -- no other caller of this function ever reaches an
        # uncaught exception on this shape (`decide()` wraps it in its own
        # outer try/except; `batch_context.live_batch_keys` and
        # `block_batch_stop.py` each put the comparison inside their own
        # try). Moving the comparison inside this try makes `_entry_live`
        # itself safe for every caller, present and future, rather than
        # requiring each new one to remember to guard it separately.
        return False


#: harmonic-forge#1381 (folded close-guard fix): the only flags an `issue close`
#: may carry besides the number and its one `--repo`, each at most once, each
#: with a value in its closed set. `gh` accepts these reasons; anything else
#: still makes the repo unbound, so `decide()` asks.
_CLOSE_REASONS = frozenset({"completed", "not planned", "duplicate"})


def _close_tail_ok(tail: list[str]) -> bool:
    """Whether the tokens after `issue close <N>` (with `--repo` removed) are a
    closed, unambiguous shape: nothing, or `--reason <reason>` and/or
    `--duplicate-of <N>`, each once. The denial's own advice (`--repo
    OWNER/REPO` in canonical form) must be followable with a reason."""
    seen: set[str] = set()
    i = 0
    while i < len(tail):
        flag = tail[i]
        if flag in seen or i + 1 >= len(tail):
            return False
        value = tail[i + 1]
        if flag == "--reason" and value in _CLOSE_REASONS:
            pass
        elif flag == "--duplicate-of" and value.isascii() and value.isdigit():
            pass
        else:
            return False
        seen.add(flag)
        i += 2
    return True


def _bound_repo(rest: list[str], verb: tuple[str, str]) -> str | None:
    """The repo a `gh <sub> <verb>` segment names, only when its argv has one
    closed shape (harmonic-forge#1339 reforge, the F1178 precedent): exactly
    one token that is or starts with `--repo`/`-R`, that token the standalone
    form with its value as the next token matching `_REPO_RE`, and every other
    token in a closed allow-list -- for `pr merge`, `_pinned_head`'s set; for
    `issue close`, only the number. Anything else is None, so `decide()` asks
    and `consume()`/`closed_keys` skip. `rest` is the argv after `gh`. Never
    guesses a repo from cwd or environment."""
    repo_tokens = [i for i, t in enumerate(rest) if t.startswith(("--repo", "-R"))]
    if len(repo_tokens) != 1:
        return None
    index = repo_tokens[0]
    if rest[index] not in ("--repo", "-R") or index + 1 >= len(rest):
        return None
    repo = rest[index + 1]
    if not _REPO_RE.match(repo):
        return None
    others = rest[:index] + rest[index + 2:]
    if others[:2] != list(verb) or len(others) < 3 or not others[2].isdigit():
        return None
    tail = others[3:]
    if verb == ("issue", "close"):
        return repo if _close_tail_ok(tail) else None
    seen: set[str] = set()
    i = 0
    while i < len(tail):
        token = tail[i]
        if token in seen:
            return None
        seen.add(token)
        if token == "--match-head-commit":
            if i + 1 >= len(tail):
                return None
            i += 2
        elif token in _MERGE_METHODS or token == "--delete-branch":
            i += 1
        else:
            return None
    return repo


#: `_advisory_repo_target`'s answer when the command's repo is not certain.
AMBIGUOUS = "<ambiguous repo>"

#: Token prefixes that name (or redirect) a `gh` command's repo or host.
_REPO_FLAG_PREFIXES = ("-R", "--repo", "--hostname")


def _advisory_repo_target(tokens: list[str]) -> str | None:
    """The repo a close/merge segment targets, for ADVISORY consumers only
    (phase check, task-list marker, waiver retirement; harmonic-forge#1339
    operator ruling: no flag grammar). Never use it to match, consume or
    prune a grant: that is `_bound_repo`.

    - `gh api`: the repo comes ONLY from the REST path; any token that is or
      starts with `-R`/`--repo`/`--hostname` anywhere (glued values included,
      e.g. `--template -Rx`) makes it `AMBIGUOUS`, so the path is never
      overridden.
    - CLI: the repo `_bound_repo` binds; else `AMBIGUOUS` when any such token
      is present; else None (no repo flag at all -- callers may use cwd)."""
    tokens = strip_invocation_prefix(tokens)
    parsed = classify_issue_close(tokens) or classify_pr_merge(tokens)
    if parsed is None:
        return None
    rest = tokens[1:]
    flagged = any(t.startswith(_REPO_FLAG_PREFIXES) for t in rest)
    if rest[:1] == ["api"]:
        return AMBIGUOUS if flagged else parsed[0]
    if parsed[0]:
        return parsed[0]
    return AMBIGUOUS if flagged else None


def _has_field(tokens: list[str], assignment: str) -> bool:
    return any(token.replace(" ", "") == assignment for token in tokens)


PROTECTED_GRAPHQL_MUTATIONS = re.compile(
    r"\b(?:closeIssue|mergePullRequest|updateIssue|updatePullRequest|"
    r"enablePullRequestAutoMerge|enqueuePullRequest|closePullRequest)\b"
)


def _protected_graphql(tokens: list[str]) -> bool:
    tokens = strip_invocation_prefix(tokens)
    if not tokens or Path(tokens[0]).name != "gh" or "api" not in tokens or "graphql" not in tokens:
        return False
    query = next((token.partition("=")[2] for token in tokens if token.startswith("query=")), None)
    return query is None or query.startswith("@") or "$" in query or bool(PROTECTED_GRAPHQL_MUTATIONS.search(query))


def _gh_reading(tokens: list[str], raw: str | None = None) -> tuple[list[str], "A.Result"] | None:
    """One segment's literal gh call and the adapter's reading of it, or None
    when the segment is not a literal gh call (harmonic-forge#1497).

    Recognition is main's: `strip_invocation_prefix` plus a `gh` basename (the
    F1498 sticky-wicket design amendment, as F1499's `_gh_reading`); containment
    is the F1447 shim's. The adapter reads only the argv after `gh`, with an
    empty environment. A fault after recognition is unparseable, never a pass."""
    tokens = strip_invocation_prefix(tokens)
    if not tokens or Path(tokens[0]).name != "gh":
        return None
    try:
        return tokens, A.classify_argv(tokens[1:], {}, raw)
    except Exception as exc:  # noqa: BLE001 - any parser fault is undecided
        return tokens, A.Result(A.UNPARSEABLE, reason=f"unparseable gh call: {type(exc).__name__}")


def _adapter_target(tokens: list[str], kind: str, verb: tuple[str, str]) -> tuple[str | None, str | None] | None:
    """`(repo, number)` for a literal gh call the adapter reads as a gated `kind`
    ("issue" close or "pr" merge), bound or unbound; None otherwise, an
    unparseable or unprovable call included (main's contract: None is "not a
    close or merge this reader can name"; `decide()` alone asks on those).
    The repo is a `gh api` call's REST path, else `_bound_repo`'s closed shape,
    never the adapter's. Every gated REST issue PATCH is a close, a reopen
    included, as the F1447 shim gates it (TC3). A CLI number counts only when
    gh_argv's parsed positional is a bare number (main's rule, read from the
    parser); a URL target gives `(_bound_repo, None)`, which is `(None, None)`
    as on main, so neither cwd nor a flag value supplies its number."""
    reading = _gh_reading(tokens)
    if reading is None:
        return None
    tokens, result = reading
    if not result.gated or result.kind != kind:
        return None
    rest = tokens[1:]
    if rest[:1] == ["api"]:
        return result.repo, result.number
    positionals = A.gh_argv.parse(rest).positionals
    if not (positionals and positionals[0].isdigit()):
        return _bound_repo(rest, verb), None
    return _bound_repo(rest, verb), result.number


def undecided(tokens: list[str], raw: str | None = None) -> str | None:
    """The adapter's reason when this literal gh segment cannot be proved not to
    be a close or merge (unparseable or unprovable), else None; a segment that
    is not a literal gh call is never undecided (harmonic-forge#1497)."""
    reading = _gh_reading(tokens, raw)
    if reading is None:
        return None
    return reading[1].reason if reading[1].outcome in (A.UNPARSEABLE, A.UNPROVABLE) else None


def classify_issue_close(tokens: list[str]) -> tuple[str | None, str | None] | None:
    """Is this segment ANY form of `gh issue close`? Returns (repo, number) --
    either may be None if unresolvable from this command alone -- or None if
    this segment is not an issue close the adapter can read."""
    return _adapter_target(tokens, "issue", ("issue", "close"))


def classify_pr_merge(tokens: list[str]) -> tuple[str | None, int | None] | None:
    """`classify_issue_close` for `gh pr merge`; the number is an int."""
    found = _adapter_target(tokens, "pr", ("pr", "merge"))
    return None if found is None else (found[0], int(found[1]) if found[1] else None)


def _ask_pr_merge_reason(tokens: list[str]) -> str:
    rest = tokens[1:]
    delete_branch = _has_field(rest, "delete_branch=true") or any(
        t in ("--delete-branch", "-d") for t in rest[2:]
    )
    reason = (
        "Merging a pull request requires the operator's explicit instruction "
        "every time -- unless a live BATCH authorization covers this exact issue."
    )
    if delete_branch:
        reason += (
            " Deleting the branch on merge also silently CLOSES any stacked "
            "child PR whose base is that branch -- retarget the child first."
        )
    return reason


#: A branch segment carrying an issue number: an optional shorthand prefix
#: letter, then the number. `l1/h1757-gate-attribution` -> ("h", "1757");
#: `feat/1754-prompt-cache-parity` -> ("", "1754"). Two digits minimum, so the
#: lane segment in `l1/...` is not itself read as issue 1.
_BRANCH_ISSUE = re.compile(r"(?:^|[/_-])([A-Za-z]?)(\d{2,})(?=$|[/_-])")

#: A title reference, and ONLY in its documented trailing-parenthetical shape:
#: `(harmonic-forge#552)`, `(hrse#1754)`, `(#552)`, `(harmonic-forge#516 AC6)`.
#:
#: Unanchored `#N` anywhere in the title is NOT accepted, because a title that
#: merely cites an issue does not fulfil it. `fix(hooks): supersedes #549` on a
#: branch carrying no number derived F549 and merged an unauthorized PR against
#: F549's grant with no prompt — two wrong outcomes from one input, since F549's
#: real PR then correctly-but-wrongly asked "already CONSUMED".
_TITLE_ISSUE = re.compile(r"\((?:([A-Za-z][A-Za-z0-9-]*)#|#)(\d+)[^)]*\)")

_SLUG_TO_REPO = {repo.split("/")[-1]: repo for repo in REPO_PREFIXES}
_PREFIX_TO_REPO = {prefix.upper(): repo for repo, prefix in REPO_PREFIXES.items()}


def _carrier_key(prefix: str, number: str, pr_repo: str) -> str | None:
    """One carrier's `(prefix, number)` -> a BATCH key, or None if unresolvable.

    An unrecognised prefix or slug yields None rather than falling back to the
    PR's own repo. Guessing here would be the one way derivation could widen
    authorization, which AC5 forbids outright.
    """
    if not prefix:
        return issue_key(pr_repo, number)
    repo = _PREFIX_TO_REPO.get(prefix.upper()) or _SLUG_TO_REPO.get(prefix.lower())
    return issue_key(repo, number) if repo else None


#: Derived carriers are cached on disk, not in memory: every hook invocation is
#: a fresh process, so an in-process cache would never see a second hit. A PR's
#: head branch and title do not change in the window between opening it and
#: merging it, and the failure mode of a stale entry is bounded — it can only
#: name an issue, and a wrong issue still has to hold a live grant whose merge
#: target the operator authorized.
#: Resolved at CALL time, never bound at import. A module-level
#: `STATE_PATH.parent / ...` constant would freeze the value the moment this
#: module is first imported, so a test patching `batch_auth.STATE_PATH` would
#: silently keep writing the real cache — the same trap `_load`'s docstring
#: names, in a second place.
CARRIER_CACHE_NAME = "pr-carriers.json"
#: Ten minutes, not hours. The cache exists to absorb a retry burst — the
#: operator merging, being prompted, and merging again — which happens inside
#: one minute. A long TTL buys nothing more and costs correctness: the head
#: branch cannot change, but the TITLE can, and editing it is the only remedy
#: available to an author who sees their PR derive to the wrong issue. A 6h
#: window meant a corrected title was ignored for 6h.
CARRIER_CACHE_TTL_SECONDS = 600
#: Bounded so the file cannot grow without limit; the interesting entries are
#: always the recent ones.
CARRIER_CACHE_MAX = 200


def _carrier_cache_read(key: str, path: Path) -> tuple[str, str] | None:
    try:
        cache = json.loads(path.read_text(encoding="utf-8"))
        entry = cache[key]
        if time.time() - float(entry["at"]) > CARRIER_CACHE_TTL_SECONDS:
            return None
        return entry["branch"], entry["title"]
    except (OSError, ValueError, KeyError, TypeError):
        return None


def _carrier_cache_write(key: str, value: tuple[str, str], path: Path) -> None:
    """Best-effort. A cache that can fail a merge is worse than no cache."""
    try:
        try:
            cache = json.loads(path.read_text(encoding="utf-8"))
            if not isinstance(cache, dict):
                cache = {}
        except (OSError, ValueError):
            cache = {}
        cache[key] = {"at": time.time(), "branch": value[0], "title": value[1]}
        if len(cache) > CARRIER_CACHE_MAX:
            newest = sorted(cache.items(),
                            key=lambda kv: kv[1].get("at", 0), reverse=True)
            cache = dict(newest[:CARRIER_CACHE_MAX])
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(json.dumps(cache), encoding="utf-8")
    except OSError:
        return


def _pr_carriers(repo: str, pr_number: int,
                 cache_path: Path | None = None) -> tuple[str, str] | None:
    """`(head branch, title)` for a PR, or None if it cannot be read.

    REST, not GraphQL — `gh api repos/{owner}/{repo}/pulls/{n}` is the REST
    endpoint the house policy prefers (R-0083); the GraphQL-backed `gh pr view`
    would answer the same question and is deliberately not used.

    Cached, because this runs inside a `PreToolUse` hook: without it, an
    operator who retries a merge three times pays three round trips before
    three prompts. A miss is one REST call on a path whose alternative is
    stopping for a human.
    """
    path = cache_path or (STATE_PATH.parent / CARRIER_CACHE_NAME)
    key = f"{repo}#{pr_number}"
    cached = _carrier_cache_read(key, path)
    if cached is not None:
        return cached
    left = _hook_seconds_left()
    if left <= 0:
        return None
    try:
        result = subprocess.run(
            ["gh", "api", f"repos/{repo}/pulls/{pr_number}",
             # `.head.ref`, NOT `.headRefName`. The latter is the GraphQL /
             # `gh pr view --json` spelling; against this REST endpoint it
             # resolves to null, which returned ("", title) rather than an
             # error. Derivation was silently TITLE-ONLY, and the
             # carriers-disagree guard below could never fire. Caught by
             # preclose inspection on this very diff; the test that "covered"
             # it asserted only the first three argv entries and stubbed the
             # rest, so the wrong field name was invisible to 90 green tests.
             "--jq", ".head.ref, .title"],
            capture_output=True, text=True, timeout=left, env=_slot_env(repo),  # harmonic-forge#804, #1178
        )
    except (OSError, subprocess.SubprocessError):
        return None
    if result.returncode != 0:
        return None
    lines = result.stdout.splitlines()
    if len(lines) < 2:
        return None
    value = (lines[0].strip(), lines[1].strip())
    _carrier_cache_write(key, value, path)
    return value


def derive_issue_key(pr_repo: str, pr_number: int, state: dict) -> str | None:
    """Which BATCH key does this PR fulfil, when no `link_pr` record says?

    AC5 (harmonic-forge#552, carried from #549's AC1/AC2). The PR number is not
    knowable when the operator types BATCH, so `link_pr` is the explicit
    mapping — but forgetting it costs a prompt on an authorization that
    genuinely exists. Both of this house's PR carriers name the issue: the head
    branch (`l1/h1757-...`, `feat/1754-...`) and the title's `(repo#N)` suffix.

    **Fail-closed in three named ways, each of which returns None and therefore
    asks.** Derivation may only stop discarding a mapping already present; it
    may never widen authorization:

      * neither carrier yields a parseable, resolvable issue number;
      * the two carriers yield DIFFERENT keys — disagreement is not a tie to be
        broken, it is evidence that at least one reading is wrong;
      * the derived key has no authorization entry at all (checked by the
        caller, which then falls through to `_diagnose`).

    The PR's own number is discarded as a candidate: `gh` appends `(#1752)` to
    a squashed title, and a PR is not an authorization for itself.

    One `gh api` call, on the path that would otherwise have stopped for a
    human anyway — the latency objection that keeps `action_landed` out of
    `decide()` does not apply to a branch whose alternative is a prompt.
    """
    carriers = _pr_carriers(pr_repo, pr_number)
    if carriers is None:
        return None
    branch, title = carriers

    keys: set[str] = set()
    for prefix, number in _BRANCH_ISSUE.findall(branch or ""):
        key = _carrier_key(prefix, number, pr_repo)
        if key:
            keys.add(key)
    for slug, number in _TITLE_ISSUE.findall(title or ""):
        key = _carrier_key(slug, number, pr_repo)
        if key:
            keys.add(key)

    keys.discard(issue_key(pr_repo, pr_number) or "")
    return keys.pop() if len(keys) == 1 else None


def _derived_merge_match(repo: str, number: int,
                         state: dict) -> tuple[str, dict, dict] | None:
    """A live, unconsumed merge target on the key this PR derives to."""
    # REPO_PREFIXES is the account boundary, not merely a shorthand table:
    # credential isolation across engagements is a standing rule, and the close
    # path already refuses an unmapped repo (`_match_issue_close` returns None
    # when `issue_key` does). Without this, a PR in an unmapped repo on another
    # account (branch `l2/h395-port`) derived H395 and merged with no prompt.
    if repo.strip().lower() not in REPO_PREFIXES:
        return None
    key = derive_issue_key(repo, number, state)
    if key is None:
        return None
    entry = state.get(key)
    if entry is None:
        return None
    for target in entry.get("targets", []):
        if "merge" not in target.get("action", "").lower():
            continue
        if target.get("consumed"):
            continue
        if target.get("pr_number") not in (None, number):
            continue
        return key, entry, target
    return None


#: harmonic-forge#1178: the whole merge-time CI read shares one budget. A
#: PreToolUse hook that times out does not block, so a slow API must end in
#: `ask` here, never in the hook runner's timeout. The budget is measured
#: from hook start (`_HOOK_T0`, this module's import), not from inside
#: `merge_ci_state`, and sits under the smallest host timeout: Codex runs
#: batch_gate with `"timeout": 10` (`.codex/hooks.json`), so 7s leaves room for
#: interpreter startup and the reply (F1178 preclose pass 1, survivor 1).
CI_READ_BUDGET_S = 7.0
_HOOK_T0 = time.monotonic()


def _ci_runner(repo: str, deadline: float):
    """`gate_ci`'s `run` contract, `(returncode, stdout-or-stderr)`, under the
    repo's slot identity (harmonic-forge#804) and one shared deadline."""
    env = _slot_env(repo)

    def run(cmd: list[str]) -> tuple[int, str]:
        left = deadline - time.monotonic()
        if left <= 0:
            return 1, "the merge-time CI read ran out of its budget"
        try:
            result = subprocess.run(cmd, capture_output=True, text=True, timeout=left, env=env)
        except (OSError, subprocess.SubprocessError) as exc:
            return 1, str(exc)
        return result.returncode, result.stdout if result.returncode == 0 else result.stderr
    return run


def merge_ci_state(repo: str, number: int, run=None) -> tuple[str, str, str | None]:
    """harmonic-forge#1178: `(state, detail, head_sha)` for the PR's live head,
    judged by `gate_ci`'s authorizing judge, the one the Lane 3 PASS gate uses.
    Only `green` lets a BATCH merge through, and only for a merge pinned to
    `head_sha` (decide()). `head_sha` is None when the head could not be read."""
    gh_tools = str(Path(__file__).resolve().parent.parent / "gh")
    if gh_tools not in sys.path:
        sys.path.insert(0, gh_tools)
    import gate_ci  # noqa: PLC0415
    run = run or _ci_runner(repo, _HOOK_T0 + CI_READ_BUDGET_S)
    code, out = run(["gh", "api", f"repos/{repo}/pulls/{number}", "--jq", ".head.sha"])
    sha = (out or "").strip()
    if code != 0 or len(sha) != 40:
        return "unknown", f"could not read PR #{number}'s head: {sha[:120]}", None
    required = gate_ci.required_checks(repo, run=run)
    if required is None:
        return "unknown", f"could not read {repo}'s required checks", sha
    state, detail = gate_ci.authorizing_conclusion(repo, sha, required, run=run)
    return state, f"{sha[:12]}: {detail}", sha


_TRUSTED_ASSOCIATIONS = frozenset({"OWNER", "MEMBER", "COLLABORATOR"})


def _local_time(value: object) -> str:
    """`instance.local_time()` for a printed time (harmonic-forge#1951), imported
    lazily and never raising, as `_deploy_target` reads instance: a display
    helper must not break the permission decision."""
    try:
        settings = str(Path(__file__).resolve().parent.parent / "settings")
        if settings not in sys.path:
            sys.path.insert(0, settings)
        import instance  # noqa: PLC0415
        return instance.local_time(value)
    except Exception:  # noqa: BLE001
        return str(value)


def _deploy_target() -> tuple[str, Path] | None:
    """harmonic-forge#1933: `(repo, checkout)` of the one repo whose deploy a
    local checkout shows (R-0369), the forge: instance.toml's `forge_root` and
    the manifest row whose checkout it is. Any other repo's deploy includes a
    restart a checkout cannot show. None when either cannot be read, so the
    close asks."""
    try:
        tools = Path(__file__).resolve().parent.parent
        for sub in ("settings", "onboard"):
            if str(tools / sub) not in sys.path:
                sys.path.insert(0, str(tools / sub))
        import instance  # noqa: PLC0415
        import manifest as _manifest  # noqa: PLC0415
        root = instance.forge_root()
        if root is None:
            return None
        for project in _manifest.load():
            if project.repo and project.checkout \
                    and project.checkout.resolve() == root.resolve():
                return project.repo.lower(), root
    except Exception:  # noqa: BLE001 - unreadable config asks
        return None
    return None


def _git_on_deadline(root: Path, deadline: float, *args: str) -> subprocess.CompletedProcess | None:
    """One read-only git call on the close check's shared deadline; None when
    the deadline is spent or the call fails to run."""
    left = deadline - time.monotonic()
    if left <= 0:
        return None
    try:
        return subprocess.run(["git", "-C", str(root), *args], capture_output=True,
                              text=True, timeout=left)
    except (OSError, subprocess.SubprocessError):
        return None


def _deploy_checkout_ready(root: Path, deadline: float) -> bool:
    """`staleness_ff`'s four read-only checks (tools/gh/staleness_ff.py:80-89),
    each its own git call on the shared deadline; never its fast-forward."""
    for name in ("MERGE_HEAD", "rebase-merge", "rebase-apply"):
        path = _git_on_deadline(root, deadline, "rev-parse", "--git-path", name)
        if path is None or path.returncode != 0 or (root / path.stdout.strip()).exists():
            return False
    dirty = _git_on_deadline(root, deadline, "status", "--porcelain", "--untracked-files=no")
    if dirty is None or dirty.returncode != 0 or dirty.stdout.strip():
        return False
    sym = _git_on_deadline(root, deadline, "symbolic-ref", "-q", "HEAD")
    if sym is None or sym.returncode != 0 or sym.stdout.strip() != "refs/heads/main":
        return False
    fresh = _git_on_deadline(root, deadline, "merge-base", "--is-ancestor", "HEAD", "origin/main")
    return fresh is not None and fresh.returncode == 0


def _imc_close_verified(repo: str, number: int, state: dict) -> bool:
    """harmonic-forge#1933 (R-0415): True only when every precondition of an
    IMC key's close reads true live, on one deadline under the hook timeout.
    Local reads first, then GitHub; the first False stops. Any exception, read
    error or spent deadline is False, which `decide()` turns into today's ask.

    a. the IMC waiver receipt is recorded (`imc_waiver.waiver_satisfied`);
    0. the session is Lane 1 (`LANE=1`);
    b. the repo is harmonic-forge and `~/harmonic-forge` is a clean `main`
       that is an ancestor of `origin/main`, holding every merge SHA from c;
    c. no revoked merge slot names a PR, every other BATCH merge slot is
       consumed (at least one) and in the issue's own repo, and each
       one's PR is merged into `main` from the key's `feat|fix/<N>-` branch
       in the slot's own repo (never a fork's same-named branch), with main CI green on its merge SHA (`gate_ci`, operator Q11);
    d. the issue carries `tooling-exception` and `preclose-inspected`;
    e. the newest comment by an OWNER, MEMBER or COLLABORATOR starts
       `## Closed — <KEY> (R-0415)` and names every merge SHA (12+ chars);
    a is read again last, so a waiver ended during the reads asks.

    This checks that labels, receipts and SHAs exist and match, not that the
    work is correct (operator Q16)."""
    try:
        deadline = _HOOK_T0 + CI_READ_BUDGET_S
        key = issue_key(repo, number)
        target = _deploy_target()
        if key is None or target is None or repo.strip().lower() != target[0]:
            return False
        # Close is Lane 1's (3-lane-protocol.md); pass-2 P2-5.
        if (os.environ.get("LANE") or "").strip() != "1":
            return False
        gh_tools = str(Path(__file__).resolve().parent.parent / "gh")
        if gh_tools not in sys.path:
            sys.path.insert(0, gh_tools)
        import gate_ci  # noqa: PLC0415
        import imc_waiver  # noqa: PLC0415
        # a
        if not imc_waiver.waiver_satisfied(imc_waiver.waiver_receipt(repo, number)):
            return False
        # b (local half)
        root = target[1]
        if not _deploy_checkout_ready(root, deadline):
            return False
        # c
        entry = state.get(key) if isinstance(state, dict) else None
        if not isinstance(entry, dict):
            return False
        merges = [t for t in entry.get("targets", []) if isinstance(t, dict)
                  and "merge" in str(t.get("action", "")).lower()]
        revoked = [t for t in merges if str(t.get("consumed_by") or "").startswith("revoked-")]
        if any(t.get("pr_number") is not None for t in revoked):
            return False  # a revoked slot still names a linked half (pass-2 P2-1)
        slots = [t for t in merges if t not in revoked]
        if any(not t.get("consumed") for t in slots):
            return False  # a linked or open half not merged under the grant
        if not slots:
            return False
        run = _ci_runner(repo, deadline)
        merge_shas: list[str] = []
        for slot in slots:
            slot_repo, pr = slot.get("repo"), slot.get("pr_number")
            if not isinstance(slot_repo, str) or not _REPO_RE.match(slot_repo) \
                    or not isinstance(pr, int) or slot_repo.lower() != repo.strip().lower():
                return False  # every half is in the issue's own repo (pass-2 P2-6)
            code, out = run(["gh", "api", f"repos/{slot_repo}/pulls/{pr}", "--jq",
                             "{merged_at, merge_commit_sha, base: .base.ref, head: .head.ref,"
                             " head_repo: .head.repo.full_name}"])
            if code != 0:
                return False
            pull = json.loads(out)
            sha = pull.get("merge_commit_sha") or ""
            if not (pull.get("merged_at") and _SHA40_RE.match(sha) and pull.get("base") == "main"
                    and str(pull.get("head_repo") or "").lower() == slot_repo.lower()
                    and imc_waiver.branch_matches(pull.get("head"), number)):
                return False
            required = gate_ci.required_checks(slot_repo, run=run)
            if required is None:
                return False
            ci, _detail = gate_ci.authorizing_conclusion(slot_repo, sha, required, run=run)
            if ci != "green":
                return False
            merge_shas.append(sha)
        # b (the merge SHAs are deployed)
        for sha in merge_shas:
            held = _git_on_deadline(root, deadline, "merge-base", "--is-ancestor", sha, "HEAD")
            if held is None or held.returncode != 0:
                return False
        # d
        code, out = run(["gh", "api", f"repos/{repo}/issues/{number}", "--jq",
                         "[.labels[].name]"])
        labels = json.loads(out) if code == 0 else []
        if "preclose-inspected" not in labels or "tooling-exception" not in labels:
            return False
        # e
        code, out = run(["gh", "api", "--paginate",
                         f"repos/{repo}/issues/{number}/comments?per_page=100", "--jq",
                         ".[] | {association: .author_association, body}"])
        if code != 0:
            return False
        trusted = [c for c in (json.loads(line) for line in out.splitlines() if line.strip())
                   if c.get("association") in _TRUSTED_ASSOCIATIONS]
        if not trusted:
            return False
        body = str(trusted[-1].get("body") or "")
        if not body.startswith(f"## Closed — {key} (R-0415)"):
            return False
        if not all(sha[:12] in body for sha in merge_shas):
            return False
        # a, re-read: a waiver ended during the reads asks (pass-2 P2-8).
        if not imc_waiver.waiver_satisfied(imc_waiver.waiver_receipt(repo, number)):
            return False
        return time.monotonic() < deadline
    except Exception:
        return False


def _close_decision(command: str, segments: list[list[str]], tokens: list[str],
                    state: dict) -> tuple[str, str]:
    """harmonic-forge#1933: `allow` only for the one canonical close of a
    live-IMC key whose R-0415 preconditions verify (`_imc_close_verified`);
    every other close, and any error, is today's ask. Never `deny`."""
    try:
        target = classify_issue_close(tokens)
        if len(segments) != 1 or target is None or not all(target):
            return "ask", ASK_ISSUE_CLOSE
        repo, number = target
        if not number.isdigit() or number != str(int(number)):
            return "ask", ASK_ISSUE_CLOSE  # zero-padded: the retire would miss it (pass-2 P2-2)
        plain = (_PLAIN_COMMAND_RE.fullmatch(command) and command.split() == tokens
                 and not _NOT_IN_A_BOUND_MERGE & set(command) and tokens[:1] == ["gh"])
        # Built from the classifier's own reading, so no gh subcommand words
        # are written here (check_gh_recognizers.py).
        canonical = tokens[:3] + [number, "--repo", repo]
        if not plain or tokens not in (canonical, canonical + ["--reason", "completed"]):
            return "ask", ASK_ISSUE_CLOSE
        if _imc_close_verified(repo, int(number), state):
            return "allow", ALLOW_IMC_CLOSE
    except Exception:
        pass
    return "ask", ASK_ISSUE_CLOSE


_REPO_RE = re.compile(r"^[A-Za-z0-9_.-]+/[A-Za-z0-9_.-]+$")
_SHA40_RE = re.compile(r"^[0-9a-f]{40}$")
_MERGE_METHODS = frozenset({"--squash", "--merge", "--rebase"})
#: harmonic-forge#1840: built from `shell_parse.PLAIN`, the one plain-word set.
_PLAIN_CLASS = "[" + re.escape("".join(sorted(PLAIN))) + "]"
_PLAIN_COMMAND_RE = re.compile(_PLAIN_CLASS + "+(?: " + _PLAIN_CLASS + "+)*")
#: harmonic-forge#1840: characters a bound merge never carries: `=` and what the
#: shared plain set adds to main's `[A-Za-z0-9_./=-]`, so a bound merge is never
#: allowed where main asked.
_NOT_IN_A_BOUND_MERGE = frozenset("=%+,:@")
#: The one bound merge form (harmonic-forge#1178, operator ruling 2026-10-26,
#: option a). Anything else asks.
CANONICAL_MERGE = ("gh pr merge <N> --repo <owner/repo> [--squash|--merge|--rebase] "
                   "[--delete-branch] --match-head-commit <40-hex sha>")


def _pinned_head(tokens: list[str]) -> str | None:
    """The SHA a merge is pinned to, only when the command is exactly the
    canonical form, every token a standalone long flag in a closed set, each at
    most once. Anything else (a short flag or cluster, `--`, `=` forms, a body
    or subject, a repeat, an unknown flag) is None, so decide() asks.

    The hook never models gh's flag grammar: three preclose rounds each found
    one more spelling that a scanner read differently from gh (a repeated pin,
    a value flag's value, a short-flag cluster). Accepting one closed shape
    makes the hook's reading and gh's the same by construction."""
    rest = strip_invocation_prefix(tokens)[1:]
    if rest[:2] != ["pr", "merge"] or len(rest) < 3 or not rest[2].isdigit():
        return None
    seen: dict[str, str] = {}
    i = 3
    while i < len(rest):
        token = rest[i]
        if token in seen:
            return None
        if token in ("--repo", "--match-head-commit"):
            if i + 1 >= len(rest):
                return None
            seen[token] = rest[i + 1]
            i += 2
        elif token in _MERGE_METHODS or token == "--delete-branch":
            seen[token] = ""
            i += 1
        else:
            return None
    methods = [m for m in _MERGE_METHODS if m in seen]
    repo, pin = seen.get("--repo", ""), seen.get("--match-head-commit", "")
    # At most one method: with none, a non-interactive gh refuses to merge at all.
    if len(methods) > 1 or not _REPO_RE.match(repo) or not _SHA40_RE.match(pin):
        return None
    return pin


def _match_pr_merge(tokens: list[str], state: dict) -> tuple[str, dict, dict] | None:
    target_info = classify_pr_merge(tokens)
    if target_info is None:
        return None
    repo, number = target_info
    if repo is None or number is None:
        return None
    # Prefer an UNCONSUMED slot; fall back to a consumed one only so
    # `_diagnose` can still say "already spent" when that is the whole truth.
    #
    # Returning the first match regardless of `consumed` was a defect
    # (harmonic-forge#549): a key holding two merge grants, the first spent and
    # the second live and linked to this very PR, resolved to the spent one and
    # asked. `decide()` marks a target consumed the moment it matches, whether
    # or not the command ran -- so a merge denied by a later guard, or
    # interrupted, permanently poisoned the first slot and every retry matched
    # the corpse instead of the live grant beside it. This is the same
    # ignoring-of-`consumed` fixed in `link_pr` above; the two together made a
    # linked, authorized, unexpired merge unreachable.
    fallback: tuple[str, dict, dict] | None = None
    for key, entry in state.items():
        for target in entry.get("targets", []):
            if "merge" not in target.get("action", "").lower():
                continue
            if target.get("repo") == repo and target.get("pr_number") == number:
                if not target.get("consumed"):
                    return key, entry, target
                if fallback is None:
                    fallback = (key, entry, target)
    if fallback is not None:
        return fallback
    # AC5: no `link_pr` record names this PR. Derive the mapping from the head
    # branch and title rather than discarding an authorization that exists.
    return _derived_merge_match(repo, number, state)


def _diagnose(tokens: list[str], state: dict, now: datetime) -> str:
    """Why no merge authorization matched.

    harmonic-forge#612: the `is_close` branch this function used to carry is
    gone -- `decide()` now returns `ASK_ISSUE_CLOSE` for every `gh issue
    close` unconditionally, before this function is ever reached for that
    command class, so a close-specific diagnosis here would be dead code.
    Only `gh pr merge`'s two live states (no live grant at all, or a live
    grant that isn't linked to this exact PR) still need telling apart.
    """
    target_info = classify_pr_merge(tokens)
    repo, number = target_info if target_info else (None, None)
    if repo is None and any(
            t.startswith(("--repo", "-R")) for t in strip_invocation_prefix(tokens)[1:]):
        # harmonic-forge#1339 reforge: a repo was named, but outside the one
        # shape `_bound_repo` binds.
        return (f"[BATCH] This merge names a repo, but not in the one bound form "
                f"`{CANONICAL_MERGE}`, so no authorization could match it.")
    if repo is None or number is None:
        return ("[BATCH] Could not resolve this command to a repo and number, "
                "so no authorization could match it. Pass an explicit --repo.")

    # A merge carries a PR number, never an issue number, so the only way it
    # reaches an authorization is a recorded `link-pr`. That call has no
    # automatic caller either, which is why this is the common case.
    live = [k for k, e in state.items() if _entry_live(e, now)
            and any("merge" in t.get("action", "").lower()
                    for t in e.get("targets", []))]
    if not live:
        return ("[BATCH] No live authorization has a merge target at all. "
                "Issue one with a chat message containing `BATCH <KEY>`.")
    linked = [f"{t.get('repo')}#{t.get('pr_number')}"
              for k in live for t in state[k].get("targets", [])
              if t.get("pr_number") is not None]
    return (f"[BATCH] {repo}#{number} is not linked to any authorization. "
            f"`gh pr merge <PR#>` carries no issue number, so the mapping only "
            f"exists if `link-pr` recorded it. Live keys: {', '.join(sorted(live))}. "
            f"Linked PRs: {', '.join(linked) or 'none'}. "
            f"Ask the operator to run `link-pr` themselves in their own terminal "
            f"(F611: it requires a real TTY, same as authorize/top-up) -- "
            f"this is not a command for this session to run.")


ASK_UNREADABLE_PAYLOAD = (
    "Could not parse the `-c` payload of a nested shell in this command, so this hook "
    "cannot tell whether it closes an issue or merges a PR -- failing closed "
    "(harmonic-forge#2022). Run the gh call as its own command, or fix the payload's quoting.")


def unreadable_payload(tokens: list[str]) -> bool:
    """True when a shell `-c` payload in this segment does not parse: the
    nested-unwrap half of decide()'s fail-closed contract (harmonic-forge#2022).
    Unconditional by design (Astra change 1, issuecomment-7904151296): never
    gated on what the payload's text names."""
    try:
        strip_invocation_prefix(tokens, strict=True)
    except ValueError:
        return True
    return False


def _release_cover(tokens: list[str], state_path: Path | None):
    """harmonic-forge#2150: the operator's `/release X.Y` approval, when it covers this
    merge, else None. Any failure is None, so today's BATCH path decides."""
    try:
        import release_grant  # noqa: PLC0415 - it imports this module
        found = release_grant.match(*classify_pr_merge(tokens), _HOOK_T0 + CI_READ_BUDGET_S,
                                    state_path)
        return found if found.state == release_grant.COVERED else None
    except Exception:  # noqa: BLE001
        return None


def decide(command: str, state_path: Path | None = None) -> tuple[str, str] | None:
    """The sole decision for `gh issue close`/`gh pr merge`, any form. See
    module docstring. Returns `("allow", reason)`, `("ask", reason)`, or
    `None` (not one of these two command classes -- silent).

    Fails toward `("ask", ...)` on anything unparseable, any internal
    exception, and any covered segment that isn't confidently resolvable to
    a live authorization -- never silent, never `allow` by default.
    """
    try:
        segments = strict_segments(command)
    except ValueError:
        return "ask", (
            "Could not safely parse this command -- failing closed rather "
            "than silently allowing a possible issue-close or PR-merge."
        )

    # NO LOCK. AC1 made `decide()` read-only, and `_save` is a temp-file +
    # atomic `os.replace`, so a lockless read can never observe a partial
    # write — it sees the state either before or after, never during.
    #
    # Holding it was actively harmful once AC5 landed: derivation shells out to
    # `gh`, `_locked_state`'s own contract forbids holding the lock across a
    # subprocess, and the lock budget is 0.4s against a measured ~0.7s API
    # call. A concurrent session's fully-authorized merge got
    # "could not acquire the lock -- failing closed" — an unexplained operator
    # prompt on a valid grant, which is the exact symptom #552 exists to end.
    try:
        state = _load(state_path)
        now = _now()
        command_hash = _command_hash(command)
        covered = False
        allow_reason: str | None = None

        for tokens in segments:
            if unreadable_payload(tokens):
                return "ask", ASK_UNREADABLE_PAYLOAD
            if _protected_graphql(tokens):
                return "ask", "GraphQL mutation is protected; use the reviewed CLI or REST authorization path."
            reason = undecided(tokens, command)
            if reason:  # never told it is an issue close
                return "ask", ("[BATCH] Cannot prove this is not an issue close or a PR merge "
                               f"({reason}); a merge binds only as `{CANONICAL_MERGE}`.")
            is_close = classify_issue_close(tokens) is not None
            is_merge = (not is_close) and classify_pr_merge(tokens) is not None
            if not is_close and not is_merge:
                continue
            covered = True

            if is_close:
                # harmonic-forge#612 AC1: BATCH never authorizes `gh issue
                # close`, whatever a state file says; a batched issue closes
                # by an explicit close command after its merge
                # (harmonic-forge#911). The one exception (harmonic-forge#1933,
                # R-0415): the canonical close of a key holding a live,
                # operator-typed IMC waiver whose preconditions all verify
                # live. Only that waiver opens it, so a BATCH grant alone still
                # asks; the strict close shim still runs after an allow, and
                # its deny wins.
                return _close_decision(command, segments, tokens, state)

            release = _release_cover(tokens, state_path)
            match = None if release else _match_pr_merge(tokens, state)
            reason = _ask_pr_merge_reason(tokens)
            # harmonic-forge#502 AC4: a prompt that does not say WHY is
            # indistinguishable from any other permission prompt. The
            # operator's own words on the incident that filed this issue:
            # "waiting for my ok to merge/close OR SOMETHING I COULDN'T
            # TELL WHAT." These four states need four different actions,
            # and only the diagnostic makes that self-service.
            if release is None and match is None:
                return "ask", reason + "\n\n" + _diagnose(tokens, state, now)
            # The release approval replaces only the BATCH lookup; the CI judge and
            # the bound form below hold for both.
            key, entry, target = match or (f"/release {release.version}", None, {})
            if entry is not None and not _entry_live(entry, now):
                return "ask", reason + (
                    f"\n\n[BATCH] {key} WAS authorized but EXPIRED at "
                    f"{_local_time(entry.get('expires_at', '?'))}. Re-issue BATCH {key}.")
            if target.get("consumed") and target.get("consumed_by") != command_hash:
                return "ask", reason + (
                    f"\n\n[BATCH] {key}'s "
                    f"{'close' if is_close else 'merge'} target is already "
                    "CONSUMED by a different command. A close is single-use "
                    "by design; a merge allocates a new target on the next "
                    "`link-pr` -- ask the operator to run that themselves "
                    "if this is a second repo (F611: TTY-gated).")
            # AC1 (harmonic-forge#552): decide() is READ-ONLY. It used to
            # set consumed/consumed_by and _save() here, which is the root
            # cause of the incident that filed #552. A PreToolUse hook
            # cannot know whether the command will run: Claude Code
            # composes PreToolUse hooks under strongest-decision-wins, so
            # another hook's `deny` lands AFTER this write, and an operator
            # decline or a failed merge never reaches execution either.
            # Three live paths consumed a slot with no action taken, and
            # F544 reached FOUR consumed merge targets all pointing at the
            # still-unmerged PR 1753 — four matches, zero executions.
            #
            # Consumption now happens in batch_consume.py on PostToolUse,
            # which fires only after the tool ran, and only once the merge
            # or close is confirmed to have actually landed (AC3).
            repo, number = classify_pr_merge(tokens)
            ci, detail, judged = merge_ci_state(repo, number)
            if release and judged and judged != release.sha:
                return "ask", reason + (
                    f"\n\n[BATCH] PR #{number}'s head moved from `{release.sha[:12]}` while it was "
                    f"checked against {key}. Run the merge again (harmonic-forge#2150).")
            if ci != "green":
                return "ask", reason + (
                    f"\n\n[BATCH] {key} is authorized, but CI on PR #{number} is {ci} "
                    f"({detail}). Not merging on an unconcluded or failing CI "
                    "(harmonic-forge#1178).")
            # F1178 preclose pass 1, survivor 2: green is a fact about one SHA,
            # so the merge must be pinned to it, or a push after this read
            # merges a head whose CI was never judged.
            # F1178 post-verdict checks 3 and 4: the segmenter and bash read a
            # mid-word `#` and a backslash-newline differently, so one SHA was
            # bound while gh enforced another. Only a string bash cannot read
            # two ways binds: plain characters, and its whitespace split is the
            # hook's own token list.
            # harmonic-forge#1840 two-pass sticky-wicket PATCH (Q4, B1): an
            # allow-list, not a deny-list: the command starts with `gh` itself,
            # so no prefix (`X=v`, `env -i`, `command`, `nohup`) that can change
            # the merge's environment reaches a bound merge. The two
            # house-mandated account wrappers keep their fixed shapes:
            # `gha <acct> pr …` and `gh-as <acct> gh pr …`. Post-verdict P2 and
            # the re-scope's post-verdict check: none of `=` or the characters
            # the shared plain set adds to main's (`%+,:@`), so a bound merge
            # allows only what main's `[A-Za-z0-9_./=-]` allowed, and
            # `gha vh+ pr …` asks as it did on main.
            plain = (_PLAIN_COMMAND_RE.fullmatch(command) and command.split() == tokens
                     and not _NOT_IN_A_BOUND_MERGE & set(command)
                     and (tokens[:1] == ["gh"]
                          or (tokens[:1] == ["gha"] and tokens[2:3] == ["pr"])
                          or (tokens[:1] == ["gh-as"] and tokens[2:4] == ["gh", "pr"])))
            pinned = _pinned_head(tokens) if plain else None
            if not judged or pinned != judged:
                return "ask", reason + (
                    f"\n\n[BATCH] {key} is authorized and CI is green on PR #{number}'s head "
                    f"`{(judged or '?')[:12]}`, but the merge is "
                    + (f"pinned to `{pinned[:12]}`" if pinned else
                       f"not in the one bound form `{CANONICAL_MERGE}`")
                    + f". Re-run it in that form with `--match-head-commit {judged or '<head sha>'}` "
                    "so the merged SHA is the one judged (harmonic-forge#1178).")
            allow_reason = f"Release-authorized ({key})" if release else f"BATCH-authorized ({key})"

        if not covered:
            return None
        return "allow", allow_reason
    except Exception:
        return "ask", (
            "Internal error classifying this command -- failing closed "
            "rather than silently allowing a possible issue-close or PR-merge."
        )


def action_landed(kind: str, repo: str, number: str | int) -> bool | None:
    """Did the merge/close this command was authorized for ACTUALLY happen?

    AC3 (harmonic-forge#552). `PostToolUse` fires on failure too — a merge that
    exits "not mergeable: the base branch policy prohibits the merge" reaches
    this code path exactly as a successful one does. Consuming unconditionally
    there would just move the over-count from PreToolUse to PostToolUse rather
    than fixing it. Two of the three no-execution paths (`deny` from a sibling
    hook, operator decline) never reach PostToolUse at all; this check is what
    covers the third.

    Cheap here, and only here: one API call after the fact, where the same call
    inside the PreToolUse path would have put network latency in front of every
    merge and close the operator issues. REST (`gh api repos/.../pulls/N`), per
    R-0083 — `gh pr view --json merged` is GraphQL-backed.

    **Deliberately NOT cached**, unlike `_pr_carriers`. That one reads two
    fields that do not change between opening a PR and merging it; this one
    asks the single question whose answer flips at exactly the moment being
    tested. A cached "not merged yet" would leave a landed merge unconsumed,
    and a cached "merged" is the wrong-consumption defect this issue exists to
    remove.

    Returns None when the answer cannot be established, and the caller then
    declines to consume — an unconsumed live grant costs one extra prompt,
    a wrongly-consumed one costs a stuck batch.
    """
    endpoint = (f"repos/{repo}/pulls/{number}" if kind == "merge"
                else f"repos/{repo}/issues/{number}")
    field = ".merged" if kind == "merge" else '.state == "closed"'
    result = subprocess.run(
        ["gh", "api", endpoint, "--jq", field],
        capture_output=True, text=True, timeout=30, env=_slot_env(repo),  # harmonic-forge#804
    )
    if result.returncode != 0:
        return None
    answer = result.stdout.strip().lower()
    if answer in ("true", "false"):
        return answer == "true"
    return None


def _relocate_target(entry: dict, is_close: bool, repo: str,
                     number) -> dict | None:
    """Re-find, in a freshly-loaded entry, the slot a pre-lock match resolved.

    The match is made OUTSIDE the lock (it can shell out to `gh`), so the dict
    it returns belongs to a state snapshot that may be stale by the time the
    write lock is held. Writing through that stale dict would silently drop a
    concurrent session's change. This finds the slot again in the current
    state, and only ever returns an UNCONSUMED one — so a slot another process
    consumed in between is never overwritten.
    """
    want = "close" if is_close else "merge"
    slots = [s for s in entry.get("targets", [])
             if want in s.get("action", "").lower()]
    if not is_close:
        for slot in slots:
            if (slot.get("repo") == repo and slot.get("pr_number") == number
                    and not slot.get("consumed")):
                return slot
    return next((s for s in slots if not s.get("consumed")), None)


def consume(command: str, state_path: Path | None = None,
            landed=None) -> list[str]:
    """Mark the targets `command` was authorized against as consumed, after it ran.

    AC2 (harmonic-forge#552). This is the write half that `decide()` used to
    perform at PreToolUse time. It runs from `batch_consume.py` on
    `PostToolUse`, which fires only once the tool has actually executed.

    `consumed_by` keeps its existing meaning — the same `_command_hash` of the
    same command text — so `decide()`'s deliberate re-allow of an identical
    retry is unaffected.

    Returns the list of keys consumed, which is **not** always at most one.
    `gh pr merge A && gh pr merge B` is the normal shape of a BATCH run, and
    the incident itself involved a bundled call: an earlier draft of this
    function returned on the first success, so the second merge landed while
    its slot still said the merge had never happened — leaving a live grant any
    later command could spend, and (because `block_batch_stop.py` keys on the
    close target) wedging every turn-end in the repo for the rest of the TTL.

    Never raises into the hook: a failure to record consumption must not break
    the session, and the cost of missing one is a single extra prompt.
    """
    landed = landed or action_landed
    actual_path = STATE_PATH if state_path is None else state_path
    try:
        segments = command_segments(command)
    except ValueError:
        return []

    # Classify BEFORE touching the state file or the lock. This runs on EVERY
    # Bash tool call in the session, and virtually none of them are a merge or
    # a close; taking an exclusive lock on all of them made every unrelated
    # command a contender for a 0.4s budget shared with the real ones.
    work: list[tuple[list[str], bool, tuple]] = []
    for raw in segments:
        tokens = strip_invocation_prefix(raw)
        close_info = classify_issue_close(tokens)
        if close_info is not None:
            work.append((tokens, True, close_info))
            continue
        merge_info = classify_pr_merge(tokens)
        if merge_info is not None:
            work.append((tokens, False, merge_info))
    if not work:
        return []

    command_hash = _command_hash(command)
    consumed: list[str] = []

    for tokens, is_close, info in work:
        repo, number = info
        if not repo or not number:
            continue
        if is_close:
            # harmonic-forge#612: BATCH never authorizes a close, so no close
            # consumes BATCH state. The one allowed close (harmonic-forge#1933,
            # an IMC key's verified R-0415 close) is authorized by the IMC
            # waiver, not a BATCH slot; `batch_consume._retire_closed_imc`
            # retires that waiver once the close lands.
            continue
        try:  # harmonic-forge#2150: beside BATCH's own slot, never instead of it
            import release_grant  # noqa: PLC0415 - it imports this module
            release_grant.spend(repo, number, landed, state_path)
        except Exception:  # noqa: BLE001 - a miss costs nothing: the PR is merged
            pass
        try:
            # Match, derive and confirm-landed all happen OUTSIDE the lock.
            # `_locked_state`'s own contract forbids holding it across a
            # subprocess, and both AC5 derivation and `action_landed` shell out
            # to `gh` — measured ~0.7s against a 0.4s lock budget, which turned
            # one session's network call into another session's spurious prompt
            # on a valid grant.
            state = _load(state_path)
            now = _now()
            match = _match_pr_merge(tokens, state)
            if match is None:
                continue
            key, entry, target = match
            if not _entry_live(entry, now) or target.get("consumed"):
                continue

            # Confirm the PR/issue the COMMAND names, not the one the slot
            # records. They agree whenever `link_pr` ran; on the AC5 derivation
            # path the slot carries no `pr_number` yet, and reading it from the
            # slot would silently skip consumption for exactly the merges
            # derivation just made possible.
            if landed("close" if is_close else "merge", repo, number) is not True:
                # Ran and did not land, or could not be established. Leave the
                # grant live — this is the whole point of the issue.
                continue

            # Only now, and only for the write.
            with _locked_state(actual_path):
                fresh = _load(state_path)
                fresh_entry = fresh.get(key)
                if fresh_entry is None or not _entry_live(fresh_entry, _now()):
                    continue
                slot = _relocate_target(fresh_entry, is_close, repo, number)
                if slot is None:
                    continue
                slot["consumed"] = True
                slot["consumed_by"] = command_hash
                if not is_close and slot.get("pr_number") is None:
                    # Persist what derivation worked out, so the mapping is on
                    # the record the operator reads rather than only in a
                    # decision that has already been made.
                    slot["repo"], slot["pr_number"] = repo, number
                _save(fresh, state_path)
                consumed.append(key)
        except Exception:
            continue
    return consumed


GATE_HOOK = "batch_gate.py"
CONSUME_HOOK = "batch_consume.py"


def _registered_hooks(settings: dict, event: str, needle: str) -> bool:
    for block in (settings.get("hooks") or {}).get(event) or []:
        for hook in block.get("hooks") or []:
            if needle in (hook.get("command") or ""):
                return True
    return False


def verify_registration(settings_path: Path | None = None) -> tuple[bool, str]:
    """Are the gate and its consumer registered at the SAME scope?

    Found by preclose inspection on harmonic-forge#552, and the sharpest
    finding of the three panels. `batch_gate.py` is registered in the USER
    settings, so `decide()` runs in every project. The consumer was registered
    in two projects' settings. In `cymagraph-infra` and `openclaw-projects` —
    both in `REPO_PREFIXES`, both BATCH-eligible — the gate therefore allowed
    and nothing ever consumed: a single-use close target silently became
    multi-use for the full 12h TTL, and `block_batch_stop.py` (which keys on
    that target) would wedge every turn-end until it expired.

    Before AC1 this could not happen, because the write lived in the
    globally-registered half. Splitting Pre from Post split the SCOPE too, and
    a prose note saying "remember to register both" is precisely the thing that
    drifts — hence a check rather than a sentence.
    """
    path = settings_path or (Path.home() / ".claude" / "settings.json")
    try:
        settings = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return False, f"could not read {path}"
    gate = _registered_hooks(settings, "PreToolUse", GATE_HOOK)
    consume_hook = _registered_hooks(settings, "PostToolUse", CONSUME_HOOK)
    if gate and consume_hook:
        return True, f"{path}: gate and consumer both registered"
    if not gate and not consume_hook:
        return True, f"{path}: neither registered (consistent)"
    missing = CONSUME_HOOK if gate else GATE_HOOK
    return False, (
        f"{path}: {GATE_HOOK if gate else CONSUME_HOOK} is registered here but "
        f"{missing} is NOT. The gate and its consumer must share a scope — a "
        f"gate without a consumer allows merges that are never marked spent.")


def _require_tty(cmd: str) -> None:
    """Refuse a minting CLI subcommand when stdin is not a real terminal
    (harmonic-forge#589, part b).

    **Corrected framing (F589 ruling, round 3):** this does NOT close the
    `CLAUDE_CODE_ENTRYPOINT` residual named in `batch_provenance.py` --
    `expand_lane_shorthand.py`'s prompt-triggered mint stays exactly as live
    and exactly as exposed to that residual as it was before this function
    existed. What this adds is a second, separate mint path (`authorize`/
    `top-up` invoked directly by the operator's own terminal) that has no
    text-parsing attack surface at all, because it never reads a prompt in
    the first place -- an agent's Bash tool call has no TTY on stdin,
    regardless of what the session's entrypoint reports. It is a safer
    alternative to point operator habit at, not a fix applied to the
    existing one.

    Also, per that same ruling: this repo's provenance checks (this one and
    the entrypoint allowlist) are **accident prevention** -- against injected
    text reaching a prompt path -- not a security boundary against a hostile
    or confused agent. Neither this function nor `CLAUDE_CODE_ENTRYPOINT`
    should be described as closing an attack surface in that stronger sense;
    a real security boundary requires a separate, operator-gated identity,
    tracked as its own follow-up issue rather than built here.

    Not even accident-proof on its own terms -- an agent could allocate a
    pty via `script`/`pty.spawn` -- but it is a real, narrow signal an
    operator's own terminal always has and a tool-launched subprocess never
    does.
    """
    if not os.isatty(0):
        print(
            f"[BATCH] refusing `{cmd}`: stdin is not a TTY. This subcommand "
            "mints a live authorization and must be run by the operator "
            "directly in their own terminal, never through an agent's tool "
            "call. If this is an agent-driven session, the operator should "
            "type `BATCH <KEY>` in chat instead.",
            file=sys.stderr,
        )
        raise SystemExit(1)


def _cli() -> None:
    import argparse

    parser = argparse.ArgumentParser(description=__doc__)
    sub = parser.add_subparsers(dest="cmd", required=True)

    p_auth = sub.add_parser("authorize", help="Write one entry per issue key")
    p_auth.add_argument("keys", nargs="+", help="Issue keys, e.g. H395 F334")
    p_auth.add_argument(
        "--action", dest="actions", action="append",
        help='e.g. "gh pr merge" or "gh issue close" -- repeatable. '
             f"Default (if omitted): both {DEFAULT_ACTIONS!r}.",
    )
    p_auth.add_argument("--ttl-hours", type=float, default=DEFAULT_TTL_HOURS)

    p_top = sub.add_parser(
        "top-up",
        help="ADD TO OR EXTEND a running batch — the safe default. Extends a "
             "live key's expiry and leaves its targets untouched; authorizes "
             "a new or expired key normally. Use this, not `authorize`, when "
             "the operator adds an issue to a batch already in flight.",
    )
    p_top.add_argument("keys", nargs="+", help="Issue keys, e.g. H395 F334")
    p_top.add_argument(
        "--action", dest="actions", action="append",
        help="Applies only to keys that are newly authorized; a live key's "
             "targets are never rewritten. Repeatable. "
             f"Default (if omitted): both {DEFAULT_ACTIONS!r}.",
    )
    p_top.add_argument("--ttl-hours", type=float, default=DEFAULT_TTL_HOURS)
    p_consume = sub.add_parser(
        "consume", help="Mark the target a command authorized as consumed, after it ran")
    p_consume.add_argument("--command", required=True)

    p_link = sub.add_parser("link-pr", help="Record the PR that fulfils an authorized issue's merge target")
    p_link.add_argument("key")
    p_link.add_argument("--repo", required=True)
    p_link.add_argument("--pr", type=int, required=True, dest="pr_number")

    p_revoke = sub.add_parser(
        "revoke",
        help="Stand down one or more keys -- marks unconsumed targets "
             "consumed rather than deleting the entry (harmonic-forge#567 "
             "AC4). A no-op on an unknown or already-consumed key.",
    )
    p_revoke.add_argument("keys", nargs="+", help="Issue keys, e.g. H395 F334")

    p_check = sub.add_parser(
        "check-hooks",
        help="Verify the gate and its consumer are registered at the same scope")
    p_check.add_argument("--settings", default=None)

    args = parser.parse_args()
    if args.cmd == "authorize":
        _require_tty("authorize")
        actions = args.actions if args.actions else list(DEFAULT_ACTIONS)
        authorize(args.keys, actions, args.ttl_hours)
        print(f"authorized {', '.join(k.upper() for k in args.keys)} for {actions!r}")
    elif args.cmd == "top-up":
        # top-up() mints exactly like authorize() for any key with no live
        # entry (module docstring, harmonic-forge#356) -- leaving this
        # subcommand ungated would be a one-flag bypass of the gate just
        # added above, since an agent could reach the same fresh-mint code
        # path by typing `top-up` instead of `authorize`.
        _require_tty("top-up")
        actions = args.actions if args.actions else list(DEFAULT_ACTIONS)
        requested = [k.upper() for k in args.keys]
        fresh = [k.upper() for k in top_up(args.keys, actions, args.ttl_hours)]
        extended = [k for k in requested if k not in fresh]
        # Say WHICH is which. top_up() returns the newly-authorized keys
        # precisely so the caller can distinguish them, and reporting one
        # undifferentiated "done" would hide the only fact that matters here:
        # an extended key kept its consumption and its PR links, a fresh one
        # never had any.
        if fresh:
            print(f"newly authorized: {', '.join(fresh)} for {actions!r}")
        if extended:
            print(f"extended (targets and links untouched): {', '.join(extended)}")
        if not fresh and not extended:
            print("nothing to do")
    elif args.cmd == "consume":
        consumed = consume(args.command)
        print(f"consumed {consumed}" if consumed else "nothing to consume")
    elif args.cmd == "link-pr":
        # F611 (corrected): the gate lives inside link_pr() itself now, not
        # here -- a direct `import batch_auth; batch_auth.link_pr(...)` call
        # bypassed a CLI-only check entirely (confirmed live in preclose
        # review). No gate needed at this dispatch site; link_pr() refuses on
        # its own regardless of call path.
        link_pr(args.key, args.repo, args.pr_number)
        print(f"linked {args.key.upper()} -> {args.repo}#{args.pr_number}")
    elif args.cmd == "revoke":
        changed = [k.upper() for k in revoke(args.keys)]
        print(f"revoked: {', '.join(changed)}" if changed else "nothing to revoke")
    elif args.cmd == "check-hooks":
        ok, message = verify_registration(
            Path(args.settings) if args.settings else None)
        print(("[OK] " if ok else "[DRIFT] ") + message)
        raise SystemExit(0 if ok else 1)


if __name__ == "__main__":
    _cli()
