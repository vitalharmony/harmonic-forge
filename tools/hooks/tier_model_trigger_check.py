#!/usr/bin/env python3
"""UserPromptSubmit hook: check the session model against every referenced
issue's Tier before a lane starts work (harmonic-forge#656).

`model_tier_gate.py` fires only on code-writing tool calls, so a `deep` plan,
handoff, review or L2D produced on Sonnet was never checked -- and on
2026-09-14 every lane ran on Sonnet. Pinning the lanes to Opus was rejected
(it burns high-tier tokens on the `fast`/`standard` majority), so this checks
at the moment work is assigned instead, when a block costs nothing. Lane 1
alone is now launched on Opus by default (operator ruling 2026-11-09,
harmonic-forge#1325); Lanes 2 and 3 stay on Sonnet.

Active only when `LANE` is `1` or `2`. Lane 3 is exempt (AC7) for the same
reason the edit gate exempts it, and a session with no `LANE` is not a lane.

For every issue reference in the prompt (AC1) -- prefixed `H<N>`/`F<N>` via
`expand_lane_shorthand`'s own parser (imported, any case), `owner/repo#N`,
a GitHub issue URL, bare `#N`, and a trigger verb followed by a bare number
or a `then`/comma chain of them (both resolved against the cwd repo through
`model_tier_gate.resolve_repo`) -- read the board Tier through
`model_tier_gate.read_tier` with `ttl=0` (a fresh read: a cached "no Tier"
would let a trigger through after the Tier is raised; at most
`_MAX_TIER_READS` per prompt, taken in prompt order). Belt/Monitor notifications arrive as prompts
too, so `vitalharmony/hrse#1830 queued-for-l2` is checked like a trigger.

- Tier `deep`, model not in `CLAUDE_HIGH_FAMILIES`: block, naming the issue,
  Tier, model and the fix. A Lane 2 session whose launcher loaded the route-floor
  mod is raised instead: this writes its marker and the prompt proceeds with a
  visible line (harmonic-forge#1250). A failed write blocks as above.
  An unconfirmed high reading that is not raised tells the session to check its
  own model id, and blocks only when the marker write fails on a typed trigger
  (harmonic-forge#1573).
- Tier unreadable, model not high (AC2): block with the error and the ways
  forward. On a high model: proceed with a visible note, so a rate-limit
  window cannot wedge the lanes.
- Tier `fast`/`standard`: proceed silently. The `/model sonnet` suggestion
  this once made on a high model was retired (harmonic-forge#1777).
- A number GitHub has no issue for (a PR number) is skipped with a note,
  never a block; only a real failure (403, timeout, network) is unreadable.
- A repo with no known board is noted on a non-high model, never read as
  "no Tier".
- Refs past the read cap block a non-high model ("too many issue references
  to check"); on a high model they are listed as unchecked.
- A prompt that is only one `PARK` line assigns no work: it passes before any
  Tier is read (harmonic-forge#2170). Any other text beside it is checked.
- `LANE_MODEL` (launch-time, which an agent cannot set on its own running
  session) skips the check with a visible note.

Fails open only on this hook's own internal exceptions (logged to stderr),
never on a failed Tier read.

Claude Code only. Codex lanes do not run this hook and are not covered.
"""

from __future__ import annotations

import json
import os
import re
import subprocess
import sys
from pathlib import Path

HOOKS_DIR = Path(__file__).resolve().parent
sys.path.insert(0, str(HOOKS_DIR))
import expand_lane_shorthand  # noqa: E402
import model_tier_gate  # noqa: E402
import repos  # noqa: E402
import route_floor_marker  # noqa: E402
import session_model  # noqa: E402

_MAX_TIER_READS = 6
# Per board read. `_MAX_TIER_READS * _READ_TIMEOUT_SECONDS` stays under the
# 30 s registration timeout; a timed-out read is a failed read, not an allow.
_READ_TIMEOUT_SECONDS = 4
_ERROR_CHARS = 200
_UNCONFIRMED_HIGH = (
    "This hook's model reading is {model}, and no route-floor marker confirms that this "
    "turn's requests go out on a high-tier model (harmonic-forge#1250)."
)
_SELF_CHECK = (
    "Session: read the exact model id in your own system prompt. If it is an Opus or "
    "Fable model, proceed, and do not ask the operator to run /model. This message blocks "
    "nothing. If the id is not an Opus or Fable model, do not start these, and ask the "
    "operator to run /model opus (or /model fable) and resend."
)
_UNCONFIRMED_BLOCK = (
    "No marker could be written, so this prompt is blocked. Resend it. If the block "
    "repeats, check that the route-floor marker directory is writable, or relaunch the "
    "lane with LANE_MODEL set. Running /model does not clear this block."
)

_VERBS = (
    r"(?:re-?)?implement|(?:re-?)?plan|fix|blueprint|test|verify"
    r"|approve\s+and\s+execute|run\s+lane\s+[123]\s+gate|lane\s+[123]\s+execute"
)
_ITEM = r"[A-Za-z]?#?\d+"
_SEP = r"\s*(?:,|&|\bthen\b|\band\b)\s*"
_VERB_CHAIN_RE = re.compile(
    rf"\b(?:{_VERBS})\s+({_ITEM}(?:(?:{_SEP})(?:(?:{_VERBS})\s+)?{_ITEM})*)\b",
    re.IGNORECASE,
)
_BARE_IN_CHAIN_RE = re.compile(r"(?<![A-Za-z#\d])(\d+)\b")
_OWNER_REPO_RE = re.compile(r"(?<![\w/.-])([A-Za-z0-9][\w.-]*/[\w.-]+)#(\d+)\b")
_ISSUE_URL_RE = re.compile(r"github\.com/([\w.-]+/[\w.-]+)/issues/(\d+)\b")
_BARE_HASH_RE = re.compile(r"(?<![\w/#&])#(\d+)\b")
_LOWER_PREFIX_RE = re.compile(r"\b([a-z])(\d{2,})\b")


def _unfenced(prompt: str) -> str:
    out, in_fence = [], False
    for line in prompt.splitlines(keepends=True):
        if expand_lane_shorthand.FENCE.match(line):
            in_fence = not in_fence
            continue
        if not in_fence:
            out.append(line)
    return "".join(out)


def _prefixed_refs(prompt: str) -> list[tuple[int, str, int]]:
    """`(position, repo, number)` for `H1830`/`h1830`, through
    `expand_lane_shorthand`'s parser, not a copy.

    The parser matches uppercase prefixes only; lane prompts are often typed
    lowercase (`plan h1430`), so a lowercase token whose letter IS a declared
    prefix is uppercased first. That is input normalization, not a second
    parse of the prefix table. The parser returns no positions, so each pair
    is located afterwards in the same unfenced text the other ref kinds are
    matched in (normalization changes case only, never offsets).
    """
    doc_text = expand_lane_shorthand.DOC_PATH.read_text(encoding="utf-8")
    prefixes = expand_lane_shorthand.parse_repo_prefixes(doc_text)

    def upper(match: re.Match) -> str:
        letter = match.group(1).upper()
        return letter + match.group(2) if letter in prefixes else match.group(0)

    normalized = _LOWER_PREFIX_RE.sub(upper, prompt)
    text = _unfenced(normalized)
    found: list[tuple[int, str, int]] = []
    for repo, number in expand_lane_shorthand.collect_live_issue_refs(normalized, doc_text):
        letters = "".join(
            letter for letter, (column, _account) in prefixes.items()
            if expand_lane_shorthand.STRIP_MARKDOWN.sub("", column).strip() == repo
        )
        match = re.search(rf"(?<![A-Za-z0-9])[{re.escape(letters)}]{number}\b", text) \
            if letters else None
        found.append((match.start() if match else len(text), repo, int(number)))
    return found


def collect_refs(prompt: str, cwd: str) -> list[tuple[str, int]]:
    """Every issue reference in the prompt, deduplicated, in prompt order.

    Prompt order, not reference-kind order (harmonic-forge#656 preclose fix
    1): the read cap applies to the first `_MAX_TIER_READS` refs, and
    grouping by kind put a bare `#1830` named first behind six `H` refs.
    `owner/repo` is lowercased (fix 2): the board lookup is keyed on
    lowercase names, and GitHub's own are case-insensitive.
    """
    found: list[tuple[int, str | None, int]] = list(_prefixed_refs(prompt))
    text = _unfenced(prompt)
    for match in _OWNER_REPO_RE.finditer(text):
        found.append((match.start(), match.group(1), int(match.group(2))))
    for match in _ISSUE_URL_RE.finditer(text):
        found.append((match.start(), match.group(1), int(match.group(2))))

    bare: list[tuple[int, int]] = [
        (m.start(), int(m.group(1))) for m in _BARE_HASH_RE.finditer(text)]
    for match in _VERB_CHAIN_RE.finditer(text):
        bare += [(match.start(1) + m.start(), int(m.group(1)))
                 for m in _BARE_IN_CHAIN_RE.finditer(match.group(1))]
    if bare:
        cwd_repo = model_tier_gate.resolve_repo(cwd) if cwd else None
        found += [(position, cwd_repo, number) for position, number in bare]

    refs: list[tuple[str, int]] = []
    for _position, repo, number in sorted(found, key=lambda item: item[0]):
        if repo and number > 0 and (repo.lower(), number) not in refs:
            refs.append((repo.lower(), number))
    return refs


def _board_owners() -> dict[str, str]:
    """`{owner/name: board_owner}` from `projects.toml`; empty if the manifest cannot load."""
    try:
        sys.path.insert(0, str(HOOKS_DIR.parent / "onboard"))
        from manifest import repo_boards  # noqa: PLC0415

        return {repo.lower(): board[0] for repo, board in repo_boards().items()}
    except Exception:  # noqa: BLE001
        return {}


def _boards() -> dict[str, str]:
    """`{owner/name: board_number}` from `projects.toml`, else the gate's
    hinted targets (the home repos) if the manifest cannot load.

    Every repo with a board is included, whatever its account (harmonic-forge#820): the read for
    a repo runs as THAT repo's own slot (`lookup_tier`), so a kenekted issue's Tier is read as
    harmonicarchitect against harmonicarchitect's board rather than skipped."""
    try:
        sys.path.insert(0, str(HOOKS_DIR.parent / "onboard"))
        from manifest import repo_boards  # noqa: PLC0415

        return {repo.lower(): board[1] for repo, board in repo_boards().items()}
    except Exception:  # noqa: BLE001
        return {repo.lower(): number
                for repo, number in model_tier_gate.HINTED_TARGETS.values()}


def _timed_run(cmd: list[str], env: dict | None = None) -> subprocess.CompletedProcess:
    return model_tier_gate.timed_run(cmd, timeout=_READ_TIMEOUT_SECONDS, env=env)


# harmonic-forge#1456: opt in to item_list_cache's projects-token board read,
# based on this process's environment.
_timed_run.board_base_env = None


class _NoBoard:
    """A repo with no board in the manifest: the Tier was never read, which
    is not the same answer as "no Tier set" (harmonic-forge#656 preclose fix 2)."""

    def __repr__(self) -> str:
        return "NO_BOARD"


NO_BOARD = _NoBoard()


def lookup_tier(repo: str, number: int, boards: dict[str, str], ttl: float = 0):
    """`(tier, error)`; `(NO_BOARD, None)` for a repo with no board, and
    LOOKUP_FAILED for every repo when `projects.toml` cannot be read.

    `ttl=0` by default (preclose fix 7): a trigger is the moment a raised Tier
    must be seen, so it never reads the edit gate's 120 s cache.
    """
    if model_tier_gate.HINTS is None:
        return model_tier_gate.LOOKUP_FAILED, "projects.toml cannot be read"
    board = boards.get(repo.lower())
    if board is None:
        return NO_BOARD, None
    owner = _board_owners().get(repo.lower())
    env = None
    try:
        sys.path.insert(0, str(HOOKS_DIR))
        import hook_identity  # noqa: PLC0415

        env = hook_identity.slot_env(repo)  # the repo's own slot, or None to inherit
    except Exception:  # noqa: BLE001 -- a hook must never fail on identity resolution
        env = None
    slot_env = env
    if env is None:
        run = _timed_run
    else:
        def run(cmd, env=slot_env):
            return model_tier_gate.timed_run(cmd, timeout=_READ_TIMEOUT_SECONDS, env=env)

        # harmonic-forge#1456: the repo's own slot is the base; projects_env
        # swaps in the projects token only for a vitalharmony slot and board.
        run.board_base_env = slot_env
    # harmonic-forge#992: the read matches the board owner. Without one from the manifest, only a
    # hinted target's owner is known (its repo's own owner owns its board); any other board's owner
    # is unknown, and guessing the repo's owner is wrong for a #820 cross-owner board.
    if not owner:
        hinted = {r.lower() for r, _n in model_tier_gate.HINTED_TARGETS.values()}
        if repo.lower() not in hinted:
            return model_tier_gate.LOOKUP_FAILED, f"no board owner resolved for {repo}"
        owner = repo.split("/", 1)[0]
    return model_tier_gate.read_tier(repo.lower(), number, board, run=run, ttl=ttl, owner=owner)


def decide(refs: list[tuple[str, int]], model: str | None, lookup,
           advisory: bool = False, raise_floor=None, raised: bool = False,
           trusted: bool = True) -> dict | None:
    """The hook's JSON output for these refs, or None for a silent allow.

    `raise_floor`, when given, writes this session's marker and says whether it did.
    `raised` means the session held a marker when the prompt arrived.
    `trusted` False means a high reading in an eligible session with no marker: the
    transcript's model came from a marker that is gone, so it says nothing about this
    turn's requests, and every branch that would block on a low model raises instead.
    """
    untrusted_high = not trusted and model_tier_gate.claude_model_is_high(model)
    high = model_tier_gate.claude_model_is_high(model) and not untrusted_high
    model_label = model or "an unresolved model"
    checked, unchecked = refs[:_MAX_TIER_READS], refs[_MAX_TIER_READS:]
    blocks: list[str] = []
    deep_refs: list[str] = []
    reasons: list[str] = []  # what each block is about, in the raise line's words
    notes: list[str] = []
    for repo, number in checked:
        ref = f"{repo}#{number}"
        tier, error = lookup(repo, number)
        if tier is NO_BOARD:
            if not high:
                notes.append(f"Tier not checked for {ref}: no project board is known for {repo}.")
        elif tier is model_tier_gate.NOT_AN_ISSUE:
            notes.append(f"{ref} is not an issue (a PR number, or no such issue); Tier not checked.")
        elif tier is model_tier_gate.LOOKUP_FAILED:
            error_text = (error or "unknown error")[:_ERROR_CHARS]
            if high:
                notes.append(f"Tier for {ref} could not be read ({error_text}).")
            else:
                reasons.append(f"Tier for {ref} could not be read ({error_text})")
                blocks.append(
                    f"Tier for {ref} could not be read ({error_text}); this session is "
                    f"{model_label}. Run /model opus (or /model fable) and resend, wait "
                    f"for the rate-limit reset and resend, or relaunch the lane with "
                    f"LANE_MODEL set."
                )
        elif tier in model_tier_gate.ESCALATING_TIERS and not high:
            deep_refs.append(f"{ref} is Tier {tier}")
            reasons.append(f"{ref} is Tier {tier}")
            blocks.append(
                f"{ref} is Tier {tier}; this session is {model_label}. "
                f"Run /model opus (or /model fable) and resend."
            )
    if unchecked:
        unchecked_text = ", ".join(f"{repo}#{number}" for repo, number in unchecked)
        if high:
            notes.append(
                "Tier not checked (more than "
                f"{_MAX_TIER_READS} issue references in one prompt): {unchecked_text}."
            )
        else:
            # Preclose fix 1: a ref past the cap was a silent bypass -- the
            # deep issue could be the seventh one named.
            reasons.append(f"Tier not checked for {unchecked_text}")
            blocks.append(
                f"Too many issue references to check -- resend naming fewer issues "
                f"(at most {_MAX_TIER_READS} are read; this session is {model_label}; "
                f"not checked: {unchecked_text})."
            )
    # On a trusted low reading only deep blocks are answered by the floor; an unreadable Tier or
    # an unchecked ref keeps its block (AC4). On an untrusted high reading every block is
    # answered: the session may really be on a high model, and a raise only ever goes up.
    answerable = (deep_refs and len(deep_refs) == len(blocks)) or (blocks and untrusted_high)
    if answerable and raise_floor is not None and raise_floor():
        # The footer keeps showing the launch model, so this line is what tells the operator.
        line = (f"{'; '.join(reasons)}: this session ({model_label}) is raised, and its requests "
                f"go out on a high-tier model. The footer still shows the launch model "
                f"(harmonic-forge#1250).")
        return {"systemMessage": "\n".join([line, *notes])}
    if blocks and untrusted_high:
        found = "; ".join(reasons) + ". " + _UNCONFIRMED_HIGH.format(model=model)
        if advisory:
            # Here a set raise_floor means the write was tried and failed: a lone
            # queued-for-l2 event is a trigger (assigned), so it is not "not a trigger".
            lead = ("Belt event not blocked. No route-floor marker could be written, so this "
                    "turn's requests are not raised. " if raise_floor is not None
                    else "Belt/task notification not blocked (it is not a trigger). ")
            message = "\n".join(
                [lead + found,
                 _SELF_CHECK, *notes]) + " (harmonic-forge#656)"
            return {"systemMessage": message,
                    "hookSpecificOutput": {"hookEventName": "UserPromptSubmit",
                                           "additionalContext": message}}
        return {"decision": "block",
                "reason": "\n".join([found + " " + _UNCONFIRMED_BLOCK, *notes])
                          + " (harmonic-forge#656)"}
    if blocks and advisory:
        # A belt/task notification is not a trigger: it lists every queued
        # issue, so blocking it would erase every belt tick of a Sonnet lane
        # (operator ruling 2026-09-14). Warn the operator and the model
        # instead; deep work actually started is still refused by
        # model_tier_gate (edits) and reported by the Stop backstop (posts).
        message = ("Belt/task notification not blocked (it is not a trigger). "
                   "Do NOT start these on this model:\n"
                   + "\n".join(blocks + notes) + " (harmonic-forge#656)")
        return {"systemMessage": message,
                "hookSpecificOutput": {"hookEventName": "UserPromptSubmit",
                                       "additionalContext": message}}
    if blocks:
        return {"decision": "block",
                "reason": "\n".join(blocks + notes) + " (harmonic-forge#656)"}
    if notes:
        return {"systemMessage": "\n".join(notes)}
    return None


_UNSET = object()
_EVENT_RE = re.compile(r"<event>(.*?)</event>", re.DOTALL)
#: The emitter's own shape (watch_lane_posts.py: `{repo}#{issue} queued-for-{lane} kind=`): a ref,
#: then the token. A line that only mentions the token is not an assignment.
_QUEUED_L2_RE = re.compile(r"^\s*[\w.-]+/[\w.-]+#\d+ queued-for-l2(?:\s|$)")


def _one_queued_issue(prompt: str, refs: list[tuple[str, int]]) -> bool:
    """A notification holding one event, every line of it `queued-for-l2`, naming one issue.

    `left-queue-for-l2`, branch-ahead and task-completion lines are not this."""
    events = _EVENT_RE.findall(prompt)
    if len(refs) != 1 or len(events) != 1 or prompt.count("<task-notification>") != 1:
        return False
    lines = [line for line in events[0].splitlines() if line.strip()]
    return bool(lines) and all(_QUEUED_L2_RE.match(line) for line in lines)


def _memoized(lookup):
    """One read per ref per prompt: the clear and `decide` see the same answer."""
    seen: dict[tuple[str, int], tuple] = {}

    def read(repo, number):
        if (repo, number) not in seen:
            seen[(repo, number)] = lookup(repo, number)
        return seen[(repo, number)]
    return read


def _may_clear(refs: list[tuple[str, int]], lookup) -> bool:
    """Every ref was read as `fast`, `standard` or no Tier, and none went unchecked (AC6).

    A PR number, an unreadable Tier, a repo with no board or a ref past the read cap
    leaves the marker: none of them says the session has left deep work."""
    if not refs or len(refs) > _MAX_TIER_READS:
        return False
    return all(lookup(repo, number)[0] in ("fast", "standard", None) for repo, number in refs)


def _only_a_park_line(prompt: str) -> bool:
    """True when the grant hook would read this prompt as a `PARK` line for a key it
    accepts, and it holds nothing else, before it or after it (harmonic-forge#2170).
    `splitlines` is how that hook reads lines. Who sent the line is not checked: it
    assigns no work."""
    head = expand_lane_shorthand.directive_head(prompt)
    park = expand_lane_shorthand._PARK_RE.match(head[0]) if head else None
    if park is None:
        return False
    key = park.group(1).upper()
    if key[1] == "0" or not repos.key_match(key):
        return False
    return not any(line.strip() for line in prompt.splitlines()[1:])


def run(payload: dict, env: dict | None = None, lookup=None, model=_UNSET) -> dict | None:
    env = os.environ if env is None else env
    if env.get("LANE") not in ("1", "2"):
        return None
    prompt = payload.get("prompt")
    if not isinstance(prompt, str) or not prompt.strip():
        return None
    if _only_a_park_line(prompt):
        return None
    cwd = payload.get("cwd") or os.getcwd()
    refs = collect_refs(prompt, cwd)
    if not refs:
        return None
    if env.get("LANE_MODEL"):
        return {"systemMessage": (
            f"LANE_MODEL={env['LANE_MODEL']} launch override is set; tier/model check "
            f"skipped for {', '.join(f'{r}#{n}' for r, n in refs)}."
        )}
    if lookup is None:
        boards = _boards()

        def lookup(repo, number):
            return lookup_tier(repo, number, boards)
    lookup = _memoized(lookup)
    session_id = payload.get("session_id")
    advisory = is_notification(prompt)
    assigned = not advisory or _one_queued_issue(prompt, refs)  # a trigger, typed or belt-delivered
    raised = route_floor_marker.exists(session_id)
    eligible = route_floor_marker.eligible(env)
    # AC6 comes before the model is read, because a raised session reads as high.
    cleared = raised and assigned and _may_clear(refs, lookup)
    if cleared:
        route_floor_marker.clear(session_id)
    if model is _UNSET:
        model = session_model.current_model(
            payload.get("transcript_path"), cwd, session_id)
    raise_floor = None
    if assigned and eligible:
        def raise_floor():
            return route_floor_marker.write(session_id)
    # With the mod, a high reading proves a high request only while the marker is on disk.
    trusted = not eligible or (raised and not cleared)
    out = decide(refs, model, lookup, advisory=advisory, raise_floor=raise_floor, raised=raised,
                 trusted=trusted)
    if not cleared:
        return out
    # The raise was announced, so its end is too: the footer never showed either.
    line = ("Route floor cleared: this session's requests go back to its launch model "
            "(harmonic-forge#1250).")
    if out is None:
        return {"systemMessage": line}
    out["systemMessage"] = "\n".join(filter(None, [line, out.get("systemMessage")]))
    return out


def is_notification(prompt: str) -> bool:
    """A harness-injected belt/Monitor/background-task event, not operator text.

    The WHOLE prompt must be one notification block: anything typed before or
    after it (e.g. a pasted tick plus `Implement H1817`) makes it operator
    text again, so a real trigger can't ride in on a pasted tag (preclose)."""
    body = prompt.strip().lstrip("\ufeff")
    return (body.startswith("<task-notification>")
            and body.endswith("</task-notification>")
            and body.count("<task-notification>") == body.count("</task-notification>"))


def main() -> None:
    try:
        payload = json.load(sys.stdin)
        if not isinstance(payload, dict):
            return
        result = run(payload)
    except Exception as exc:  # noqa: BLE001 -- fail open on the hook's own bugs only
        print(f"tier_model_trigger_check: internal error, allowing: {exc!r}", file=sys.stderr)
        return
    if result:
        print(json.dumps(result))


if __name__ == "__main__":
    main()
