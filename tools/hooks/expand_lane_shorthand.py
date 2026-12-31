#!/usr/bin/env python3
"""UserPromptSubmit hook: expand lane-shorthand tokens inline before the
prompt reaches the model (harmonic-forge#383).

The token set is parsed from rules/lane-shorthand.md at hook runtime --
never re-declared here -- so a new row in the doc expands with no hook
edit (AC2). A malformed or unreadable doc fails open: the prompt passes
through byte-for-byte rather than blocking the operator's message. A
single malformed row (e.g. an empty Account cell) must not poison
expansion of every OTHER, well-formed token in the same prompt --
repo_issue_gloss() below is deliberately defensive rather than relying
on the outer fail-open try/except, which would otherwise blank the
whole prompt over one bad row (preclose review, correctness lens).

Expansion is additive annotation only (AC3): each recognized token gets
a bracketed gloss appended immediately after it; the operator's literal
text is never rewritten or dropped. Matches inside fenced code blocks are
left alone (AC4).

Discrimination (AC4), and its known limit: the lane-status and
EOQ/BATCH branches match only whole tokens read verbatim from the doc's
own tables/headings, so an ordinary English word never accidentally
matches unless it is actually listed there. The repo-prefix branch is
different -- it is a *generated* pattern (single letter + digits), not a
closed vocabulary, so it cannot rely on doc membership alone; single
capital-letter tokens (H, F, P, O, I, K) collide with common prose (HTML
heading levels, priority language, function keys). Every currently-active
issue number in this system is 2+ digits (see rules/lane-shorthand.md's
own examples: H26, H767, F316, F383, K42, H1304) with single-digit
numbers belonging to issues long since closed, so the repo-prefix pattern
requires 2+ digits -- this removes the H1/H2/F5/P0/P1/O2/I5 class of
false positive while still matching real usage. It is a mitigation, not
a proof: a 2+-digit collision (e.g. "H26 bus route") remains possible in
principle. Flagged as a residual, accepted risk rather than solved.

Run: reads the UserPromptSubmit JSON payload on stdin, writes
{"hookSpecificOutput": {"hookEventName": "UserPromptSubmit",
"additionalContext": "..."}} or, on any parse/doc failure, exits 0 with
no output (pass-through).

Live issue re-read (harmonic-forge#397): whenever the prompt contains a
real (`/`-bearing) repo-prefixed issue reference -- the same tokens the
inline gloss above already recognizes -- this hook also live-fetches
that issue's current body and full comment list via `gh issue view` and
appends them to additionalContext. This is the mechanism half of
R-0211/R-0212 (the live-re-read rules): the fetch fires on
every match, unconditionally, regardless of whether the surrounding
prompt looks like a fresh "Implement #N" or a bare continuation
("continue", "unblocked") -- the regex match is on the token, not on
the verb around it, so both shapes are covered identically by
construction (AC3). No caching: a stale re-read defeats the point.
K/P-style account-only prefixes (no real `owner/repo` shorthand) are
never fetched -- there is nothing to `gh issue view`. A fetch failure
(network, auth, rate-limit, deleted issue) fails open with an explicit
"could not fetch" marker in the injected context, never a silent drop
and never a blocked prompt.
"""
import json
import os
import re
import subprocess
import sys
from datetime import datetime, timezone
from pathlib import Path
from typing import NamedTuple

from hook_identity import slot_env as _slot_env

# harmonic-forge#1663: importing does not arm; `main` arms on its first line.
sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "onboard"))
try:
    import manifest_overlay
except Exception:  # guarded as batch_gate guards it
    # If manifest_overlay cannot import, no code path in this process can read
    # the overlay through it, so there is nothing to refuse: arming is a no-op
    # and the hook expands exactly as it did before arming existed, instead of
    # exiting 1 on every prompt (harmonic-forge#1663 pass-1 survivor 1).
    class manifest_overlay:  # stands in for the module
        @staticmethod
        def refuse_reads(reason: str) -> None:
            pass

DOC_PATH = Path(__file__).resolve().parent.parent.parent / "rules" / "lane-shorthand.md"

TABLE_ROW = re.compile(r"^\|\s*`([^`]+)`\s*\|\s*(.+?)\s*\|")
FENCE = re.compile(r"^\s*```")
LANE_TEMPLATE = re.compile(r"^L<N>([A-Z])$")
STRIP_MARKDOWN = re.compile(r"\*\*|`")


def _section(lines: list[str], heading: str) -> list[str]:
    out: list[str] = []
    in_section = False
    for line in lines:
        if line.startswith("## "):
            in_section = line.strip() == f"## {heading}"
            continue
        if in_section:
            out.append(line)
    return out


def parse_lane_tokens(text: str) -> dict[str, str]:
    """## Lane status tokens table -> {TOKEN: meaning}. Skips the header/
    separator rows (their first cell isn't backtick-quoted).

    The doc's grammar is "L + lane digit + one letter" -- most rows are
    concrete tokens (L2D, L3F, ...), but the BLOCKED row is written as
    the metavariable template `L<N>B` (harmonic-forge#383 preclose
    review, all five lenses independently: a literal-string parse of
    that key can never match a real prompt, silently dropping the one
    token the doc calls load-bearing). A template row expands into its
    three concrete instances (L1B, L2B, L3B), all sharing the row's
    meaning text.
    """
    tokens: dict[str, str] = {}
    for line in _section(text.splitlines(), "Lane status tokens"):
        m = TABLE_ROW.match(line)
        if not m:
            continue
        key, meaning = m.group(1), m.group(2)
        template = LANE_TEMPLATE.match(key)
        if template:
            letter = template.group(1)
            for n in (1, 2, 3):
                tokens[f"L{n}{letter}"] = meaning
        else:
            tokens[key] = meaning
    return tokens


def parse_repo_prefixes(text: str) -> dict[str, tuple[str, str]]:
    """## Repo prefixes table -> {PREFIX: (repo_column, account_column)}."""
    prefixes: dict[str, tuple[str, str]] = {}
    lines = _section(text.splitlines(), "Repo prefixes")
    for line in lines:
        cells = [c.strip() for c in line.strip().strip("|").split("|")]
        if len(cells) < 3:
            continue
        prefix_m = re.match(r"^`([^`]+)`$", cells[0])
        if not prefix_m:
            continue
        prefix = prefix_m.group(1)
        if len(prefix) != 1 or not prefix.isalpha():
            continue
        repo_m = re.match(r"^`([^`]+)`$", cells[1])
        repo = repo_m.group(1) if repo_m else cells[1]
        prefixes[prefix] = (repo, cells[2])
    return prefixes


def parse_named_directives(text: str) -> dict[str, str]:
    """`## `EOQ`` / `## `BATCH`` style headings -> {TOKEN: full Meaning
    paragraph}. Both are prose grammar, not table rows, so they're parsed
    separately from parse_lane_tokens().

    Captures the WHOLE paragraph after "Meaning:" (up to the next blank
    line or heading), not just the first physical line -- the doc hard-
    wraps at ~72 columns, and a single-line, non-DOTALL capture truncates
    mid-sentence (harmonic-forge#383 preclose review, 3 of 5 lenses,
    live-reproduced: EOQ ended on a dangling "It", BATCH was cut before
    naming what it authorizes). Wrapped lines are collapsed to one
    paragraph; markdown emphasis markers are stripped.
    """
    out: dict[str, str] = {}
    for m in re.finditer(r"^## `([A-Z]+)`.*$", text, re.MULTILINE):
        token = m.group(1)
        start = m.end()
        next_heading = re.search(r"^## ", text[start:], re.MULTILINE)
        section = text[start : start + next_heading.start()] if next_heading else text[start:]
        meaning_m = re.search(r"Meaning:\s*(.+?)(?:\n\s*\n|\Z)", section, re.DOTALL)
        if meaning_m:
            collapsed = re.sub(r"\s+", " ", meaning_m.group(1)).strip()
            out[token] = STRIP_MARKDOWN.sub("", collapsed)
    return out


def repo_issue_gloss(repo: str, account: str, number: str) -> str:
    """Never raises: a malformed row (e.g. an empty Account cell) must
    degrade to a plain fallback for THAT token, not crash the regex
    substitution mid-prompt and silently blank every other token's
    expansion too (harmonic-forge#383 preclose review, correctness lens,
    live-reproduced IndexError). Renders the full account text rather
    than truncating to its first word -- the doc's own K/P caveats
    ("separate account, separate credentials"; "repo does not yet exist")
    are the load-bearing part of those two rows and must not be dropped.
    """
    clean_repo = STRIP_MARKDOWN.sub("", repo).strip()
    if "/" in clean_repo:
        return f"{clean_repo}#{number}"
    clean_account = STRIP_MARKDOWN.sub("", account).strip() or "unknown account"
    return f"{clean_repo} issue #{number} (account: {clean_account})"


def build_annotator(text: str):
    lane_tokens = parse_lane_tokens(text)
    prefixes = {p: rc for p, rc in parse_repo_prefixes(text).items() if p != "L"}
    directives = parse_named_directives(text)

    lane_alt = "|".join(re.escape(t) for t in sorted(lane_tokens, key=len, reverse=True))
    directive_alt = "|".join(re.escape(t) for t in sorted(directives, key=len, reverse=True))
    prefix_alt = "|".join(re.escape(p) for p in prefixes)

    parts = []
    if lane_alt:
        parts.append(rf"(?P<lane>\b(?:{lane_alt})\b)")
    if directive_alt:
        # Anchored to the START of the line (optional leading whitespace),
        # never matched mid-sentence (harmonic-forge#569 preclose review,
        # live-reproduced: bare "NOW" is an ordinary English word, unlike
        # EOQ/BATCH, so `\b(?:...)\b` alone injected the interrupt gloss
        # into prose that merely discussed or quoted the token -- "the
        # issue says: requires an explicit `NOW` token" and a blockquoted
        # "NOW is the marker" both got rewritten as a live interrupt
        # instruction). Every directive's own grammar ("`EOQ`/`NOW` +
        # trailing instruction") already means it leads the message, so
        # this matches the doc's stated grammar rather than narrowing it.
        parts.append(rf"(?:^[ \t]*)(?P<directive>(?:{directive_alt})\b)")
    if prefix_alt:
        # 2+ digits: see module docstring "Discrimination (AC4)" -- removes
        # the H1/H2/F5/P0/P1/O2/I5 single-digit prose-collision class.
        parts.append(rf"(?P<repo>\b(?:{prefix_alt})\d{{2,}}\b)")
    if not parts:
        return None
    pattern = re.compile("|".join(parts))

    def gloss(match: re.Match) -> str:
        gd = match.groupdict()
        if gd.get("lane"):
            return f"{match.group(0)} [{lane_tokens[match.group(0)]}]"
        if gd.get("directive"):
            # `match.group(0)` may include the leading whitespace consumed
            # by the line-start anchor (see build_annotator); the dict key
            # is the bare token, captured separately in the named group.
            return f"{match.group(0)} [{directives[gd['directive']]}]"
        if gd.get("repo"):
            token = match.group(0)
            prefix_char = token[0]
            number = token[1:]
            repo, account = prefixes[prefix_char]
            return f"{token} [{repo_issue_gloss(repo, account, number)}]"
        return match.group(0)

    return pattern, gloss


def annotate(prompt: str, doc_text: str) -> str:
    built = build_annotator(doc_text)
    if built is None:
        return prompt
    pattern, gloss = built

    out_segments = []
    in_fence = False
    for line in prompt.splitlines(keepends=True):
        if FENCE.match(line):
            in_fence = not in_fence
            out_segments.append(line)
            continue
        if in_fence:
            out_segments.append(line)
            continue
        out_segments.append(pattern.sub(gloss, line))
    return "".join(out_segments)


def collect_live_issue_refs(prompt: str, doc_text: str) -> list[tuple[str, str]]:
    """Distinct (repo, number) pairs for every real (`/`-bearing)
    repo-prefixed issue reference in the prompt, outside fenced code
    blocks -- the set `main` live-fetches the home repos of (harmonic-forge#397)
    and the Tier trigger check reads (`tier_model_trigger_check._prefixed_refs`).
    Reuses build_annotator()'s own pattern so the fetch set is always
    exactly the set of tokens the inline gloss already recognizes; no
    second, divergent parse of the doc. Account-only prefixes (no `/` in their
    repo column) are excluded -- nothing to fetch -- and so are repos that are not
    home and not on forge's own account (harmonic-forge#806, #1598)."""
    built = build_annotator(doc_text)
    if built is None:
        return []
    pattern, _gloss = built
    try:
        scope = _manifest_scope()
        forge = scope.forge_project()
    except Exception:  # no manifest module: as with no known forge, drop nothing
        forge = None
    prefixes = {p: rc for p, rc in parse_repo_prefixes(doc_text).items() if p != "L"}
    seen: list[tuple[str, str]] = []
    in_fence = False
    for line in prompt.splitlines(keepends=True):
        if FENCE.match(line):
            in_fence = not in_fence
            continue
        if in_fence:
            continue
        for match in pattern.finditer(line):
            if not match.groupdict().get("repo"):
                continue
            token = match.group(0)
            prefix_char, number = token[0], token[1:]
            repo, account = prefixes.get(prefix_char, ("", ""))
            clean_repo = STRIP_MARKDOWN.sub("", repo).strip()
            if "/" not in clean_repo:
                continue
            # harmonic-forge#806: K, Y and D live on another account. The inline gloss still
            # fires, but no live fetch: this hook has no per-account identity, `Y2038` and
            # `D30` are ordinary prose, and a false positive would cost a doomed cross-account
            # `gh` call plus a misleading "fetch failed" block in the model's context.
            # With no known forge account nothing is dropped: the Tier check reads this list.
            on_account = STRIP_MARKDOWN.sub("", account).strip().lower()
            if not (forge is None or on_account.startswith((forge.account or "").lower())
                    or scope.home_project(clean_repo)):
                continue
            pair = (clean_repo, number)
            if pair not in seen:
                seen.append(pair)
    return seen


# harmonic-forge#397/#399 preclose-inspection finding, live-reproduced:
# an unbounded fetch measured ~93k characters (~23k tokens) for one real
# issue, re-injected in full on every continuation-shaped trigger --
# exactly the shape ("continue H1252", "H1252 unblocked") this feature
# exists to serve. These caps bound the injected block per issue while
# keeping it useful for "did I already see this" -- most-recent comments
# matter more than oldest for a mechanical re-read, so truncation drops
# from the front (oldest), not the back.
_BODY_CHAR_CAP = 4000
_MAX_COMMENTS_SHOWN = 8
_COMMENT_CHAR_CAP = 1500

# harmonic-forge#397/#399 preclose-inspection finding, round 2, live-
# reproduced: the per-issue cap above bounds ONE issue's block, but a
# prompt naming many issues (the routine Lane 1 status-sweep shape) has
# no aggregate bound -- measured live at 243k characters for 25 refs, and
# at a fetch time (14.9s for 25 refs, worst case ~8s x N) that can exceed
# this hook's own settings.json timeout, silently killing the hook and
# dropping BOTH the live re-read AND the base #383 shorthand expansion
# with no marker -- exactly the silent-drop this feature's own contract
# forbids. `_MAX_LIVE_FETCHES` bounds worst-case wall time to
# `_MAX_LIVE_FETCHES * _FETCH_TIMEOUT_SECONDS` (20s), safely under the
# 25s hook timeout with headroom; refs beyond the cap get an explicit
# "not fetched" marker, never a silent drop.
_MAX_LIVE_FETCHES = 4
_FETCH_TIMEOUT_SECONDS = 5

# harmonic-forge#1778: Claude Code replaces a hook output over 10,000
# characters with a 2 KB preview, which loses the re-read when it is largest.
_TOTAL_CHAR_CAP = 9500
#: Room for `_truncate`'s own suffix, which it adds after its limit.
_TRUNCATE_SUFFIX = 45


def _truncate(text: str, cap: int) -> str:
    if len(text) <= cap:
        return text
    return text[:cap] + f"\n...[truncated, {len(text) - cap} more characters]"


def _cut(text: str, limit: int) -> str:
    """`text` in at most `limit` characters, `_truncate`'s suffix included."""
    return text if len(text) <= limit else _truncate(text, max(0, limit - _TRUNCATE_SUFFIX))


def _lane1_comment_filter():
    """`fetch_lane1_context.is_lane1_comment`, imported rather than copied
    (harmonic-forge#698 AC1: one filter, not two). None if it cannot load --
    the caller then withholds every comment, never shows them unfiltered."""
    try:
        sys.path.insert(0, str(Path(__file__).resolve().parent.parent / "gh"))
        from fetch_lane1_context import is_lane1_comment

        return is_lane1_comment
    except Exception:
        return None


def _lane3_view(comments: list[dict]) -> tuple[list[dict], str]:
    """The comments a `LANE=3` session may see, plus a header line saying
    what was withheld (harmonic-forge#698).

    Lane 3 must not see Lane 2's comments before deriving its spec (R-0163,
    the hrse#824 exception), and this hook runs before any tool can -- so an
    unfiltered re-read voided two hrse specs in two minutes. The filter
    applies for the whole Lane 3 session, not only until its spec is posted
    (DJC 1): recognizing "Lane 3's spec exists" means classifying a comment
    Lane 3 writes by hand, and a false positive there re-opens an exposure
    that cannot be undone, while staying filtered costs one manual
    full-thread read once gate execution starts.
    """
    is_lane1 = _lane1_comment_filter()
    if is_lane1 is None:
        return [], (f"Lane 3 view: all {len(comments)} comment(s) withheld -- "
                    "the Lane-1 filter failed to load (harmonic-forge#698). "
                    "Use `fetch_lane1_context.py`.")
    kept = [c for c in comments if is_lane1(c.get("body") or "")]
    return kept, (f"Lane 3 view (harmonic-forge#698, R-0163): {len(kept)} "
                  f"Lane-1 comment(s) shown, {len(comments) - len(kept)} "
                  "withheld (Lane 2/3 posts). After your spec is posted, read "
                  "the full thread with `gh api repos/OWNER/REPO/issues/N/"
                  "comments --paginate`.")


def fetch_issue_context(repo: str, number: str, timeout: int = _FETCH_TIMEOUT_SECONDS,
                        lane: str | None = None) -> str | None:
    """Live `gh issue view` fetch of one issue's current title/state/body/
    comment list (harmonic-forge#397 AC2 -- "not cached"; bounded per
    harmonic-forge#399's preclose finding, see module-level caps above).
    Returns a formatted block, or None on any failure (network, auth,
    rate-limit, timeout, malformed JSON) -- the caller fails open on None
    rather than ever blocking the prompt on a fetch problem.

    `lane` defaults to the session's `LANE`; for Lane 3 only Lane-1 comments
    are shown (harmonic-forge#698, see `_lane3_view`). The filtered data stays
    in `_FETCHED` for this run, so `_fit` can render it smaller without a
    second fetch (harmonic-forge#1778)."""
    if lane is None:
        lane = os.environ.get("LANE", "")
    try:
        result = subprocess.run(
            [
                "gh", "issue", "view", number, "--repo", repo,
                "--json", "title,state,updatedAt,body,comments,url",
            ],
            capture_output=True, text=True, timeout=timeout, check=False,
            env=_slot_env(repo),  # harmonic-forge#804
        )
    except (OSError, subprocess.TimeoutExpired):
        return None
    if result.returncode != 0:
        return None
    try:
        data = json.loads(result.stdout)
    except (json.JSONDecodeError, ValueError):
        return None
    comments = data.get("comments") or []
    body = data.get("body") or "(empty)"
    lane_note = None
    if lane == "3":
        if "/pull/" in (data.get("url") or ""):
            # A PR number resolves here too, and a PR body is the
            # implementer's own report -- withheld whole, not filtered.
            body, comments = "(withheld in Lane 3 -- pull request body)", []
            lane_note = ("Lane 3 view (harmonic-forge#698, R-0163): this is a "
                         "pull request; its body and comments are withheld.")
        else:
            comments, lane_note = _lane3_view(comments)
    _FETCHED[(repo, number)] = {**data, "body": body, "comments": comments,
                                "lane": lane, "lane_note": lane_note}
    return _render_issue(repo, number, _MAX_COMMENTS_SHOWN, _BODY_CHAR_CAP)


#: `(repo, number)` -> the data `fetch_issue_context` read in this run, after
#: the Lane 3 filter. `main` clears it.
_FETCHED: dict[tuple[str, str], dict] = {}


def _render_issue(repo: str, number: str, max_comments: int, body_cap: int) -> str:
    """One fetched issue's block: its newest `max_comments` comments, and its
    body cut to `body_cap`."""
    data = _FETCHED[(repo, number)]
    comments, lane, lane_note = data["comments"], data["lane"], data["lane_note"]
    lines = [
        f"### {repo}#{number} -- {data.get('title') or '(no title)'} "
        f"[{data.get('state') or '?'}]",
        f"Updated: {data.get('updatedAt') or '?'} | Comments: {len(comments)}",
        *([lane_note] if lane_note else []),
        "",
        "Body:",
        _truncate(data["body"], body_cap),
    ]
    if comments:
        lines.append("")
        shown = comments[max(0, len(comments) - max_comments):]
        omitted = len(comments) - len(shown)
        if omitted > 0:
            # Lane 3 is pointed at the filtered fetch, never the full thread.
            history = (f"`fetch_lane1_context.py --repo {repo} --issue {number}`"
                       if lane == "3" else
                       f"`gh issue view {number} --repo {repo} --comments`")
            lines.append(
                f"Comments (most recent {len(shown)} of {len(comments)}, "
                f"{omitted} earlier omitted -- {history} for the full history):"
            )
        else:
            lines.append("Comments:")
        for c in shown:
            author = (c.get("author") or {}).get("login") or "unknown"
            lines.append(f"--- {author} @ {c.get('createdAt') or '?'} ---")
            lines.append(_truncate(c.get("body") or "(empty)", _COMMENT_CHAR_CAP))
    return "\n".join(lines)


_EXPANSION_HEAD = "Lane-shorthand expansion (harmonic-forge#383):\n"
_REREAD_HEAD = ("Live issue re-read, mechanically enforced on every trigger "
                "(harmonic-forge#397, R-0212):\n\n")


def _shrink_issue(ref: tuple[str, str], block: str, limit: int) -> tuple[str, bool]:
    """`(block, whether the printed body is shorter than the real one)` in at
    most `limit` characters: oldest comments go first, one at a time, then the
    body. The heading line always stays, whatever the limit."""
    data = _FETCHED.get(ref)
    body_cut = data is not None and len(data["body"]) > _BODY_CHAR_CAP
    if len(block) <= limit:
        return block, body_cut
    heading = block.split("\n", 1)[0]
    if data is None:
        return (_cut(block, limit) if limit >= len(heading) + _TRUNCATE_SUFFIX else heading), True
    for count in range(min(len(data["comments"]), _MAX_COMMENTS_SHOWN), -1, -1):
        smaller = _render_issue(*ref, count, _BODY_CHAR_CAP)
        if len(smaller) <= limit:
            return smaller, body_cut
    room = limit - len(_render_issue(*ref, 0, 0))
    return (_render_issue(*ref, 0, room) if room > 0 else heading), True


def _trim_note(trimmed: list[tuple[tuple[str, str], bool]], lane: str) -> str:
    """The last line: each trimmed issue and the command that reads the rest."""
    notes = []
    for (repo, number), body_cut in trimmed:
        if lane == "3":  # never the full thread (R-0163)
            how = f"`fetch_lane1_context.py --repo {repo} --issue {number}`"
        else:
            how = f"`gh api repos/{repo}/issues/{number}/comments --paginate`"
            if body_cut:
                how += f" and `gh api repos/{repo}/issues/{number} --jq .body`"
        notes.append(f"{repo}#{number}: {how}")
    return "Trimmed to fit this hook's size limit. Read the rest with -- " + "; ".join(notes)


def _unfetched_line(skipped: list[tuple[str, str]], limit: int) -> str:
    """The issues past the fetch cap, in one line of at most `limit` characters.
    The names that do not fit are counted. Empty when not even one name fits."""
    lead = (f"Not fetched -- more than {_MAX_LIVE_FETCHES} issue references in one prompt; "
            "re-read these manually before acting: ")
    names = [f"{repo}#{number}" for repo, number in skipped]
    for count in range(len(names), 0, -1):
        left_out = len(names) - count
        line = lead + ", ".join(names[:count]) + (
            f"; {left_out} more named issue(s) are not listed here: re-read them manually." if left_out else "")
        if len(line) <= limit:
            return line
    return ""


def _fit(receipt: str, expanded: str, blocks: list[tuple[tuple[str, str], str | None]],
         skipped: list[tuple[str, str]]) -> str:
    """The same content as `main` prints, inside `_TOTAL_CHAR_CAP`
    (harmonic-forge#1778). `blocks` pairs each issue with its full block, or
    None when the fetch failed. The receipt is never trimmed.

    Space is reserved before anything is cut, and nothing is cut after the parts
    are joined, so the trim note is always whole and always last. What a small
    part leaves unused goes to the larger ones."""
    left = _TOTAL_CHAR_CAP - (len(receipt) + 2 if receipt else 0)
    named = len(blocks) + len(skipped)
    fetched = [(ref, block) for ref, block in blocks if block is not None]
    note = _trim_note([(ref, True) for ref, _ in fetched], os.environ.get("LANE", "")) if fetched else ""
    if expanded:
        whole = [*(block or _failed_block(ref) for ref, block in blocks),
                 _unfetched_line(skipped, sys.maxsize), note]
        needed = len(_REREAD_HEAD) + sum(len(p) + 2 for p in whole)
        expanded = _cut(_EXPANSION_HEAD + expanded, max(left // 2, left - needed) if named else left)
        left -= len(expanded) + 2
    if not named:
        return "\n\n".join(p for p in (receipt, expanded) if p)
    parts = {ref: block.split("\n", 1)[0] if block else _failed_block(ref) for ref, block in blocks}
    room = left - len(_REREAD_HEAD) - sum(len(p) + 2 for p in [*parts.values(), note])
    unfetched = _unfetched_line(skipped, room - 2)
    if room < 0 or (skipped and not unfetched):
        reread = f"{named} named issue(s) are not shown here: re-read them manually."
        return "\n\n".join(p for p in (receipt, expanded, reread) if p)
    room -= len(unfetched) + 2 if unfetched else 0
    trimmed: dict[tuple[str, str], bool] = {}
    smallest_first = sorted(fetched, key=lambda pair: len(pair[1]))
    for done, (ref, block) in enumerate(smallest_first):
        heading = len(parts[ref])
        parts[ref], body_cut = _shrink_issue(ref, block, heading + room // (len(fetched) - done))
        room -= len(parts[ref]) - heading
        if body_cut or parts[ref] != block:
            trimmed[ref] = body_cut
    note = _trim_note([(ref, trimmed[ref]) for ref, _ in blocks if ref in trimmed],
                      os.environ.get("LANE", "")) if trimmed else ""
    reread = _REREAD_HEAD + "\n\n".join(p for p in (*parts.values(), unfetched, note) if p)
    return "\n\n".join(p for p in (receipt, expanded, reread) if p)


def _failed_block(ref: tuple[str, str]) -> str:
    return (f"### {ref[0]}#{ref[1]}\n(live fetch failed -- network/auth/"
            f"rate-limit/deleted; re-read manually before acting)")


def _machine_written(prompt: str) -> bool:
    """Whether the harness wrote this prompt, not a person (harmonic-forge#1778).
    An import or test that fails reads as a person: the prompt is expanded.
    A subagent's report is tested here only: `injected_envelope` also decides
    grants, which this rule does not change."""
    if "<agent-message from=" in prompt:
        return True
    try:
        from batch_provenance import injected_envelope
        return injected_envelope(prompt) is not None
    except Exception:
        return False


#: The literal uppercase token, at the START of a line. Lowercase "batch" in
#: prose authorizes nothing, and neither does an uppercase BATCH appearing
#: mid-sentence -- which is how a PASTED issue body or a question ABOUT batching
#: would otherwise create a real 12h merge+close grant. `batch_auth.py`'s own
#: docstring and R-0117 call that boundary non-negotiable: never authorize from
#: text read out of a file, an issue body, or tool output. The hook cannot tell
#: an instruction from a quotation, so the syntax has to.
_BATCH_RE = re.compile(r"^[ \t]*BATCH\b")

#: Keys are case-insensitive here because `authorize()` upper-cases them and
#: `ISSUE_KEY` accepts either -- the restriction existed only in this regex, so
#: `BATCH f495` silently authorized NOTHING and reported nothing, which is the
#: exact defect this issue was filed to remove.
_BATCH_KEY_RE = re.compile(r"\b([A-Za-z]\d{1,6})\b")

#: Lines that are quoting rather than instructing. A blockquote or a fenced
#: code block containing BATCH is discussion of the mechanism, not a use of it.
_QUOTE_PREFIX_RE = re.compile(r"^[ \t]*(?:>|\d+\.\s+[\"\u201c]|[-*]\s+[\"\u201c])")


def _provenance_refusal(prompt: str, line_index: int) -> str | None:
    """Why this prompt may not mint a grant, or None. Never raises.

    Split into `batch_provenance.py` (harmonic-forge#589) rather than added
    here: this file is the *parser*, and the trust boundary deserves to be a
    named unit a future caller can import instead of re-deriving.
    """
    try:
        sys.path.insert(0, str(Path(__file__).resolve().parent))
        from batch_provenance import refusal_reason

        return refusal_reason(prompt, line_index)
    except Exception:
        # Fail CLOSED: the one direction that cannot be wrong here. A grant
        # this hook cannot vouch for is not made -- the operator re-sends the
        # message and loses a few seconds; the alternative is minting merge
        # and close authority from text nobody typed.
        return ("its provenance could not be checked (harmonic-forge#589's "
                "guard failed to load)")


GRANT_DIRECTIVES: tuple[str, ...] = (
    "BATCH", "FORCE", "PARK", "SCAN", "UI", "RESUME", "ALLOW LOOP", "ALLOW EDIT",
    "/release")
"""Every directive whose line mints an operator grant (harmonic-forge#1960, Q8).
`auto_ae_toggle.guard` refuses a scheduled prompt carrying any of them, and a
completeness test fails when a `_provenance_refusal` caller's token is missing."""

GRANT_DIRECTIVE_RE = re.compile(
    r"^[ \t]*(" + "|".join(re.escape(name) for name in GRANT_DIRECTIVES) + r")(?:[ \t]|$)")


#: Zero-width characters a "blank" line may hold, as `start_gate._ZERO_WIDTH`
#: (harmonic-forge#1965 pass 2): a line of only these is blank, never the head.
_ZERO_WIDTH = "\u200b\u200c\u200d\u2060\ufeff"


def directive_line_index(lines: list[str]) -> int | None:
    """Index of the prompt's directive line: `0` when line 0 is not blank, else
    `None`. A grant directive counts only on the prompt's literal first line
    (operator ruling Q6, harmonic-forge#1960), so a leading blank line no longer
    qualifies. One definition for every first-line grant."""
    return 0 if lines and lines[0].strip() else None


def directive_head(prompt: str) -> tuple[str, bool] | None:
    """`(line, placed)` for the one line FORCE, PARK, UI and RESUME read, else
    None (harmonic-forge#1965, RR6). The line is the prompt's first non-blank
    line (blank includes zero-width characters, `_ZERO_WIDTH`), when it could
    carry a typed directive (not opening a fence and not
    quote-prefixed). `placed` is True only when it is the literal first line
    (`directive_line_index`): a directive after leading blank lines is read
    unplaced, so it is still refused for placement (operator Q7). A
    directive-shaped line after text, or inside a fence or quote, is never read
    and draws no refusal."""
    lines = prompt.splitlines()
    head = next((index for index, line in enumerate(lines)
                 if not re.fullmatch(rf"[\s{_ZERO_WIDTH}]*", line)), None)
    if head is None or head not in dict(directive_lines(prompt)):
        return None
    return lines[head], directive_line_index(lines) == head


def carries_grant_directive(text: str) -> str | None:
    """The first grant directive any line of `text` opens with, else None."""
    for line in text.splitlines():
        match = GRANT_DIRECTIVE_RE.match(line)
        if match:
            return match.group(1)
    return None


def directive_lines(prompt: str):
    """Yield `(index, line)` for every line that could carry a typed directive:
    outside fenced code blocks and not quote-prefixed (`_QUOTE_PREFIX_RE`).

    Shared by BATCH (`_scan_batch`) and `ALLOW LOOP` (`grant_loop_override.py`,
    harmonic-forge#659) so the two directives cannot disagree about what counts
    as quoting. A courtesy, not the trust boundary -- `_provenance_refusal` is.
    """
    # CommonMark fences (harmonic-forge#895): opened by >=3 backticks or
    # tildes after up to 3 spaces; closed only by the SAME character, at least
    # the opener's length, followed by nothing but whitespace.
    opener: str | None = None
    for index, line in enumerate(prompt.splitlines()):
        match = _FENCE_RE.match(line)
        if opener is None:
            if match:
                opener = match.group(1)
                continue
        else:
            if (match and match.group(1)[0] == opener[0]
                    and len(match.group(1)) >= len(opener) and not match.group(2).strip()):
                opener = None
            continue
        if _QUOTE_PREFIX_RE.match(line):
            continue
        yield index, line


#: Any indentation opens a fence, as before the CommonMark change: a quoted,
#: indented fence is still quotation (harmonic-forge#895 sticky-wicket).
_FENCE_RE = re.compile(r"^[ \t]*(`{3,}|~{3,})(.*)$")


def _valid_prefixes() -> set[str]:
    """The BATCH key letters: `projects.toml`'s prefixes, empty when it cannot be read."""
    try:
        from batch_auth import REPO_PREFIXES
        return {p.upper() for p in REPO_PREFIXES.values()}
    except Exception:  # fail closed: no letter is a key
        return set()


def _scan_batch(prompt: str) -> tuple[int, list[str]] | None:
    """The first BATCH line's index and keys, BEFORE any provenance test.

    Private on purpose. `batch_keys()` is the public answer and is gated; a caller that
    wants the raw parse has to say so, and the only one that does is `authorize_batch()`,
    which needs the keys in order to name them in its refusal.
    """
    valid = _valid_prefixes()
    for index, line in directive_lines(prompt):
        match = _BATCH_RE.match(line)
        if not match:
            continue
        keys = [k.upper() for k in _BATCH_KEY_RE.findall(line[match.end():])]
        # Only real repo prefixes, none on an empty map (harmonic-forge#1596): `BATCH F495
        # before Q4` otherwise wrote a `Q4` grant no command could consume, pending 12h.
        keys = [k for k in keys if k[0] in valid]
        if keys:
            return index, list(dict.fromkeys(keys))
    return None


def batch_keys(prompt: str) -> list[str]:
    """Issue keys a BATCH message authorizes, in order, deduplicated.

    Keys are collected from the BATCH token to the END OF THAT LINE, not from
    immediately after it. The first cut required them adjacent and returned
    nothing for the message that actually prompted this issue:

        BATCH these tooling issues F495, F497, F498, F500, H1631 - implement,
        merge and close and don't stop or wait for HITL

    Five keys, four intervening words, zero authorized. A parser that only
    handles the terse form is the same failure as no parser, because the
    operator writes sentences.

    Bounded to the line so a later paragraph mentioning an unrelated issue is
    not swept in. Uppercase `BATCH` is required, so prose about batching
    authorizes nothing.

    **Empty for a prompt the operator did not type** (harmonic-forge#589) --
    a subagent report, a slash-command envelope, a peer session's message, or
    a proposal line carrying its emitter's own "not an authorization"
    disclaimer. The gate lives here, in the one function that turns text into
    keys, so a future second caller inherits it instead of re-deriving it.
    """
    scan = _scan_batch(prompt)
    if scan is None:
        return []
    line_index, keys = scan
    if _provenance_refusal(prompt, line_index) is not None:
        return []
    return keys


def authorize_batch(prompt: str, state_path: Path | None = None,
                    session_id: str | None = None,
                    dry_run: bool = False) -> "str | DryRun | None":
    """Create the authorization a BATCH message asks for (harmonic-forge#502).

    **This is the half that never existed.** Typing `BATCH F495,F497` had no
    mechanical effect: `authorize()`'s only caller was its own CLI, so the
    actor that had to notice the keyword and run the command was the assistant
    session, from memory, every time. It did not, the state file's newest entry
    was eleven days stale, and an unattended batch stalled for hours on a
    permission prompt that was correctly refusing a grant nobody had made.

    Two merge targets per key, not one. A cross-repo issue needs one merge per
    repo -- harmonic-forge#497 needed two and the second fell closed to Ask
    because `authorize` grants a single slot. Two covers the common shape;
    `link_pr` allocates beyond that (harmonic-forge#502 AC8).

    `state_path` exists so tests can never reach the operator's real store.
    It was absent at first and the tests patched a module global instead; one
    path slipped through and rewrote live authorizations, extending two
    long-expired August grants by twelve hours. A test that can touch
    production state is a defect regardless of whether it currently does.

    Returns a one-line receipt for `additionalContext`, or "" when the prompt
    is not a BATCH message. **Never raises** -- this runs on every prompt, and
    a failure here must never cost the operator their message.

    A BATCH line the operator did not type is refused OUT LOUD, not dropped
    silently (harmonic-forge#589). Silence is how the incident that produced
    that issue stayed invisible for a full turn: the receipt is the only thing
    in this path anyone reads. A refusal that says which keys it declined and
    why is also what makes the next occurrence a report rather than a
    discovery.

    `dry_run=True` (harmonic-forge#1651, as #1775 for IMC) runs the scan and
    provenance checks, then stops before `top_up`; it returns a `DryRun`, or
    None when the prompt carries no BATCH line.
    """
    result = _authorize_batch(prompt, state_path, session_id, dry_run)
    return _dry(result) if dry_run else result


def _authorize_batch(prompt: str, state_path: Path | None, session_id: str | None,
                     dry_run: bool) -> "str | DryRun":
    scan = _scan_batch(prompt)
    if scan is None:
        if _valid_prefixes() or not any(_BATCH_RE.match(text) for _, text in directive_lines(prompt)):
            return ""
        why = getattr(sys.modules.get("batch_auth"), "REPO_PREFIXES_ERROR", None) or "no repo maps"
        return (f"BATCH REFUSED: projects.toml could not be read ({why}), so no prefix is a "
                "BATCH key. Nothing was authorized (harmonic-forge#1596).")
    line_index, keys = scan
    refusal = _provenance_refusal(prompt, line_index)
    if refusal is not None:
        return (f"BATCH REFUSED for {', '.join(keys)}: {refusal}. Nothing was "
                "authorized and every merge and close still prompts. If you "
                "meant to authorize these, send BATCH in your own message.")
    if dry_run:  # stop before the write and its lock
        return DryRun(True, f"BATCH: would authorize {', '.join(keys)}")
    try:
        sys.path.insert(0, str(Path(__file__).resolve().parent))
        from batch_auth import DEFAULT_TTL_HOURS, top_up

        # harmonic-forge#612: no `gh issue close` target -- BATCH grants
        # merges only. A batched issue closes by an explicit close command
        # after its merge (harmonic-forge#911), not a target here.
        # harmonic-forge#1145, #2242: only this operator-prompt path re-arms a key
        # with no merge left, used or revoked (an ended IMC waiver revokes them).
        rearmed: list[str] = []
        fresh = top_up(keys, actions=["gh pr merge", "gh pr merge"],
                       state_path=state_path, session_id=session_id,
                       rearm_used_up=True, rearmed=rearmed)
    except Exception as exc:
        return (f"BATCH authorization FAILED for {', '.join(keys)}: {exc}. "
                "Every merge will prompt. Fix before relying on it.")
    extended = [k for k in keys if k not in fresh and k.upper() not in rearmed]
    parts = []
    if rearmed:
        parts.append(f"re-armed {', '.join(rearmed)} (nothing was left on the old grant; 2 fresh merge "
                     f"slots each, {DEFAULT_TTL_HOURS:g}h TTL)")
    if fresh:
        parts.append(f"authorized {', '.join(fresh)} (2 merge slots each, "
                     f"{DEFAULT_TTL_HOURS:g}h TTL)")
    if extended:
        # Said explicitly: a re-mention EXTENDS, it does not reset. Replacing
        # would silently un-consume an already-spent single-use close.
        parts.append(f"extended {', '.join(extended)} (already live; "
                     "consumption and PR links preserved)")
    return "BATCH: " + "; ".join(parts) + " — written before this turn's " \
           "first tool call (harmonic-forge#502)." + _grant_record_note(keys)


def _grant_record_note(keys: list[str]) -> str:
    """What puts this grant on GitHub, where forge's `merge-record` check reads it
    (harmonic-forge#2242). This hook never waits on GitHub, so it only says so."""
    sys.path.insert(0, str(Path(__file__).resolve().parent.parent / "gh"))
    from _lane3_env import FORGE_REPO
    from batch_auth import REPO_PREFIXES

    prefix = REPO_PREFIXES.get(FORGE_REPO)
    if not prefix or not any(key.upper().startswith(prefix) for key in keys):
        return ""
    if os.environ.get("LANE") in ("2", "3"):
        return " GitHub needs the grant on record too: Lane 1's next belt tick posts it."
    return (" GitHub needs the grant on record too, so run this now, in its own Bash call: "
            "`python3 tools/gh/merge_grant.py sync`")


#: `IMC` (harmonic-forge#895, R-0384): uppercase, a whole word. Lowercase is
#: noticed only so it can be refused out loud.
_IMC_RE = re.compile(r"\bIMC\b")
_IMC_ANY_CASE_RE = re.compile(r"\bimc\b", re.IGNORECASE)
_IMC_LABEL = "tooling-exception"


def _manifest_scope():
    import manifest_scope  # `onboard` is on sys.path from the top of this file

    return manifest_scope


def _imc_module():
    sys.path.insert(0, str(Path(__file__).resolve().parent.parent / "gh"))
    import imc_waiver

    return imc_waiver


def read_issue_labels(repo: str, number: int,
                      timeout: int = _FETCH_TIMEOUT_SECONDS) -> tuple[list[str] | None, str]:
    """One `gh api repos/<r>/issues/<N>` read, which spends no GraphQL budget
    (harmonic-forge#2055: `gh issue view` does, and a drained one stopped 11
    waivers). The gh shim refuses `search/issues` from this caller. `(labels, "")`, or
    `(None, reason)` on any failure, a shim refusal included."""
    try:
        result = subprocess.run(
            ["gh", "api", f"repos/{repo}/issues/{number}"],
            capture_output=True, text=True, timeout=timeout, check=False,
            env=_slot_env(repo),  # harmonic-forge#804
        )
    except subprocess.TimeoutExpired:
        return None, f"the label read timed out after {timeout}s"
    except OSError as exc:
        return None, f"the label read could not run ({exc})"
    if result.returncode != 0:
        detail = (result.stderr or result.stdout or "").strip().splitlines()
        return None, ("the label read failed or was refused"
                      + (f" ({detail[0][:160]})" if detail else ""))
    try:
        data = json.loads(result.stdout)
        return [str(item.get("name")) for item in data.get("labels") or []], ""
    except (ValueError, AttributeError, TypeError):
        return None, "the label read returned unparseable output"


def authorize_imc(prompt: str, session_id: str | None, lane: str | None,
                  label_reader=None, now=None, dry_run: bool = False):
    """Record an IMC waiver for each key after `IMC` on the BATCH line
    (harmonic-forge#895). Mints NOTHING: the merge grant is `authorize_batch`'s,
    and nothing here touches the batch state, so no refusal here can affect it.

    Returns a receipt for `additionalContext`, or "" when the prompt carries no
    IMC token at all. Every refusal names its key and reason. Never raises.

    `dry_run=True` (harmonic-forge#1775, as #1639 for FORCE/PARK/SCAN/UI) runs
    the placement, provenance, LANE, key-map and home-repo checks, then stops
    before the label read and the write; it returns a `DryRun`, or None when
    the prompt carries no IMC token.
    """
    try:
        result = _authorize_imc(prompt, session_id, lane, label_reader or read_issue_labels,
                                now, dry_run)
    except Exception as exc:  # fail closed: nothing recorded
        result = f"IMC REFUSED: the IMC check failed ({type(exc).__name__}: {exc}). No waiver recorded."
    return _dry(result) if dry_run else result


def imc_keys(line: str) -> list[str] | None:
    """The issue keys after uppercase `IMC` on a BATCH line, in order,
    deduplicated, real repo prefixes only; None when the line has no `IMC`.

    The pure key parse `_authorize_imc` runs, shared with `grant_reference.py`
    (harmonic-forge#1775) so the two hooks cannot disagree about which keys a
    line names."""
    imc = _IMC_RE.search(line)
    if imc is None:
        return None
    valid = _valid_prefixes()
    keys = [k.upper() for k in _BATCH_KEY_RE.findall(line[imc.end():])]
    return list(dict.fromkeys(k for k in keys if k[0] in valid))


def _authorize_imc(prompt, session_id, lane, label_reader, now, dry_run=False):
    directive = dict(directive_lines(prompt))
    lines = prompt.splitlines()
    scan = _scan_batch(prompt)
    batch_index = scan[0] if scan else None
    notes: list[str] = []
    for index, line in enumerate(lines):
        if index == batch_index or not _IMC_ANY_CASE_RE.search(line):
            continue
        if index not in directive:
            notes.append("IMC REFUSED: an IMC line inside a fenced block or blockquote is "
                         "quotation, not an instruction. No waiver recorded.")
        elif _IMC_RE.search(line):
            notes.append("IMC REFUSED: IMC needs BATCH first on the same line (`BATCH [<keys>] "
                         "IMC <keys>`; write each key once). No waiver recorded.")
    if batch_index is None:
        return " ".join(dict.fromkeys(notes))
    line = lines[batch_index]
    keys = imc_keys(line)
    if keys is None:
        if _IMC_ANY_CASE_RE.search(line):
            notes.append("IMC REFUSED: `imc` must be uppercase IMC. No waiver recorded.")
        return " ".join(dict.fromkeys(notes))
    if not keys:
        notes.append("IMC REFUSED: no issue keys follow IMC on the BATCH line.")
        return " ".join(notes)
    refused: list[str] = []

    def refuse_all(reason: str) -> str:
        notes.append(f"IMC REFUSED for {', '.join(keys)}: {reason}. No waiver recorded; the "
                     "BATCH grant on the same line is unaffected.")
        return " ".join(notes)

    # The operator types IMC as the prompt's first line, unindented. Anywhere
    # else (an indented code block, a list-item fence, an HTML comment, a
    # pasted post below the first line) it is quotation, however the Markdown
    # nests (harmonic-forge#895 reforged pass 1).
    first = directive_line_index(lines)
    if batch_index != first or not line.startswith("BATCH"):
        return refuse_all("IMC is honored only on the prompt's first line, typed unindented")
    provenance = _provenance_refusal(prompt, batch_index)
    if provenance is not None:
        return refuse_all(provenance)
    if lane != "1":
        return refuse_all(f"LANE is {lane!r}, and IMC is recorded only in a LANE=1 session")
    imc = _imc_module()
    recorded: list[str] = []
    for key in keys:
        target = imc.key_target(key)
        if target is None:
            refused.append(f"{key}: no repo maps to its prefix")
            continue
        repo, number = target
        if not imc.is_home_repo(repo):
            refused.append(f"{key}: {repo} is a cross-account repo, and IMC fails closed there")
            continue
        if dry_run:  # stop before the label read and the write
            recorded.append(key)
            continue
        labels, why = label_reader(repo, number)
        if labels is None:
            refused.append(f"{key}: {why}")
            continue
        if _IMC_LABEL not in labels:
            refused.append(f"{key}: {repo}#{number} does not carry `{_IMC_LABEL}`")
            continue
        moment = now or imc._now()
        imc.write_json_atomic(imc.hook_record_path(key), {
            "key": key, "repo": repo, "issue": number, "granted_at": imc._iso(moment),
            "session_id": session_id or "", "line": line, "hook_version": imc.HOOK_VERSION,
        })
        recorded.append(key)
    if dry_run and recorded:
        # harmonic-forge#1651: a partial line carries its per-key refusals, built
        # exactly as the real run builds them below, so a caller can relay them.
        partial = tuple(f"IMC REFUSED for {item}. No waiver recorded; the BATCH grant "
                        "is unaffected." for item in refused)
        return DryRun(True, " ".join((f"IMC: would check labels and record "
                                      f"{', '.join(recorded)}",) + partial), partial)
    if recorded:
        notes.append(f"IMC: waiver hook record written for {', '.join(recorded)} "
                     f"({imc.TTL_HOURS:g}h to start the run; R-0384). Next: "
                     "`python3 tools/gh/imc_waiver.py record --key <K>` on a "
                     "`feat|fix/<N>-` branch.")
    for item in refused:
        notes.append(f"IMC REFUSED for {item}. No waiver recorded; the BATCH grant is unaffected.")
    return " ".join(notes)


#: `FORCE <KEY>: <reason>` (harmonic-forge#1169): uppercase, unindented, on the
#: prompt's first line. A lowercase or misplaced FORCE is refused out loud.
#: harmonic-forge#1174, #1244, #1565, #1756: `FORCE <KEY> [reforge|route|ci-outage|rebase <sha> | cluster]: <reason>`. The
#: tokens between the key and the colon are captured loosely and validated in
#: `_force_mode`, so a malformed mode gets its own refusal, never the
#: "first line" message.
_FORCE_RE = re.compile(r"^FORCE[ \t]+([A-Za-z]\d{1,6})((?:[ \t]+[^ \t:]+)*?)[ \t]*:[ \t]*(.*)$")
_FORCE_SHA_RE = re.compile(r"^[0-9a-f]{12,40}$")
#: Route and ci-outage bind the whole head: 12 hex is birthday-searchable (harmonic-forge#1244).
_FORCE_FULL_SHA_RE = re.compile(r"^[0-9a-f]{40}$")
#: harmonic-forge#1291: the precheck gate's refusal id (12 hex, as printed).
_FORCE_REFUSAL_ID_RE = re.compile(r"^[0-9a-f]{12}$")


#: harmonic-forge#1663 (operator D94): the argument each typed FORCE mode takes,
#: as `(pattern, form, wrong-count refusal, bad-value refusal)`; a None pattern
#: takes no argument. The mode SET is `force_grant._AUTHORIZES` (less `plain`,
#: the untyped mode), never this table: a mode added there with no shape here
#: is refused by name, and a shape here for a mode not there is unknown.
_FORCE_ARGS: dict[str, tuple[re.Pattern | None, str, str, str]] = {
    "reforge": (_FORCE_SHA_RE, "<sha>",
                "a reforge FORCE names the head it approves: `FORCE <KEY> reforge <sha>: <reason>`",
                "{value!r} is not a 12-40 character hex commit SHA"),
    # harmonic-forge#1244, #1565: route and ci-outage bind the full head SHA.
    "route": (_FORCE_FULL_SHA_RE, "<sha>",
              "a route FORCE names the head it releases: `FORCE <KEY> route <sha>: <reason>`",
              "{value!r} is not a full 40-character hex commit SHA, which a route FORCE needs"),
    "ci-outage": (_FORCE_FULL_SHA_RE, "<sha>",
                  ("a ci-outage FORCE names the head it releases: "
                   "`FORCE <KEY> ci-outage <sha>: <reason>`"),
                  "{value!r} is not a full 40-character hex commit SHA, which a ci-outage FORCE needs"),
    "cluster": (None, "", "a cluster FORCE takes no SHA: `FORCE <KEY> cluster: <reason>`", ""),
    # harmonic-forge#1756: the hand-resolved head --rebase-verdict records, all 40 hex.
    "rebase": (_FORCE_FULL_SHA_RE, "<sha>",
               "a rebase FORCE names the hand-resolved head: `FORCE <KEY> rebase <sha>: <reason>`",
               "{value!r} is not a full 40-character hex commit SHA, which a rebase FORCE needs"),
    # harmonic-forge#1291: the id the gate's refusal printed, never "the newest refusal".
    "gate": (_FORCE_REFUSAL_ID_RE, "<refusal-id>",
             "a gate FORCE names the refusal it releases: `FORCE <KEY> gate <refusal-id>: <reason>`",
             "{value!r} is not a 12-character hex refusal id"),
}


def _force_modes() -> list[str]:
    """Every typed FORCE mode, from `force_grant._AUTHORIZES` (D94); `plain` is untyped."""
    return [mode for mode in _force_module()._AUTHORIZES if mode != "plain"]


def _force_typed(mode: str) -> str:
    """`mode` as typed: with its argument placeholder when it takes one."""
    spec = _FORCE_ARGS.get(mode)
    return f"{mode} {spec[1]}" if spec and spec[0] is not None else mode


def _force_forms() -> str:
    forms = [f"`{_force_typed(mode)}`" for mode in _force_modes()]
    return ", ".join(forms[:-1]) + f" and {forms[-1]}" if len(forms) > 1 else "".join(forms)


def _force_alternatives() -> str:
    return " | ".join(_force_typed(mode) for mode in _force_modes())


def _force_mode(tokens: list[str]) -> tuple[str, str | None] | str:
    """`(mode, bound argument)` for a FORCE line's mode tokens, or a refusal reason.
    The modes are `force_grant._AUTHORIZES`'s keys (harmonic-forge#1663, D94)."""
    if not tokens:
        return "plain", None
    word, rest = tokens[0], tokens[1:]
    if word not in _force_modes():
        return f"unknown FORCE mode {word!r}: the modes are {_force_forms()} (lowercase)"
    if word not in _FORCE_ARGS:
        return (f"FORCE mode {word!r} is a force_grant mode this hook has no argument shape "
                "for, so it cannot be parsed (harmonic-forge#1663); add it to `_FORCE_ARGS`")
    pattern, _form, wrong_count, bad_value = _FORCE_ARGS[word]
    if pattern is None:
        return wrong_count if rest else (word, None)
    if len(rest) != 1:
        return wrong_count
    value = rest[0] if word == "gate" else rest[0].lower()
    if not pattern.match(value):
        return bad_value.format(value=rest[0])
    return word, value


#: The `*_ANY_RE` patterns below test only `directive_head`'s line. Their
#: indent class `\s` is Unicode whitespace, so a first line indented with a
#: non-breaking space is refused for placement, never silent (harmonic-forge#1965, RR7).
_FORCE_ANY_RE = re.compile(rf"^[\s{_ZERO_WIDTH}]*force\s+[A-Za-z]\d{{1,6}}\b", re.IGNORECASE)
#: An unindented, uppercase FORCE first line that is not the grammar: well placed, malformed.
_FORCE_MALFORMED_RE = re.compile(r"^FORCE\s+\S")


class DryRun(NamedTuple):
    """An authorizer's dry-run answer (harmonic-forge#1639): `ok` is True only
    when every check passed and the write function, run with `dry_run=True`,
    returned the grant it would have written. `receipt` is the refusal as the
    prompt hook would print it, or a "would grant" line. Callers read `ok`,
    never the text. `refused` (harmonic-forge#1651) holds the per-key refusal
    notes of an answer that is ok for some keys and refused for others (IMC's
    partial line), each as the prompt hook would print it."""
    ok: bool
    receipt: str
    refused: tuple[str, ...] = ()


def _dry(result) -> "DryRun | None":
    """An authorizer's result as a dry run: None where it would stay silent
    (no line of its kind), its DryRun when it would grant, else a refusal."""
    if isinstance(result, DryRun):
        return result
    if not result:
        return None
    return DryRun(False, result)


def _gate_module():
    sys.path.insert(0, str(Path(__file__).resolve().parent.parent / "precheck"))
    import gate

    return gate


def _force_module():
    sys.path.insert(0, str(Path(__file__).resolve().parent.parent / "gh"))
    import force_grant

    return force_grant


def authorize_force(prompt: str, session_id: str | None, lane: str | None, now=None,
                    dry_run: bool = False):
    """Write a PENDING FORCE grant (harmonic-forge#1169 AC1). Nothing can use it
    until `force_grant.py record` posts and refetches it (AC2). Returns a
    receipt for `additionalContext`, or "" when no line looks like FORCE.
    Every refusal says why and writes nothing. Never raises."""
    try:
        result = _authorize_force(prompt, session_id, lane, now, dry_run)
    except Exception as exc:  # fail closed: nothing written
        result = f"FORCE REFUSED: the FORCE check failed ({type(exc).__name__}: {exc}). No grant written."
    return _dry(result) if dry_run else result


def _authorize_force(prompt, session_id, lane, now, dry_run=False):
    head = directive_head(prompt)
    if head is None:
        return ""
    typed, placed = head
    if not (_FORCE_ANY_RE.match(typed) or _FORCE_MALFORMED_RE.match(typed.lstrip())):
        return ""
    # The same placement rule IMC is honored by: the prompt's first line, typed
    # unindented, uppercase. Anywhere else it is quotation (harmonic-forge#895).
    first = 0
    if not placed:
        return ("FORCE REFUSED: FORCE is honored only as the prompt's first line, typed "
                "unindented and uppercase, as `FORCE <KEY>: <reason>`. No grant written.")
    match = _FORCE_RE.match(typed)
    if match is None and _FORCE_MALFORMED_RE.match(typed):
        return ("FORCE REFUSED: the line needs a key like F1244 and a colon before the reason. "
                f"The form is `FORCE <KEY> [{_force_alternatives()}]: <reason>`. "
                "No grant written.")
    if match is None:
        return ("FORCE REFUSED: FORCE is honored only as the prompt's first line, typed "
                "unindented and uppercase, as `FORCE <KEY>: <reason>`. No grant written.")
    key, reason = match.group(1).upper(), match.group(3).strip()
    mode = _force_mode(match.group(2).split())
    if isinstance(mode, str):
        return f"FORCE REFUSED for {key}: {mode}. No grant written (harmonic-forge#1174)."
    mode, sha_prefix = mode
    if not reason:
        return f"FORCE REFUSED for {key}: the reason is empty. No grant written."
    provenance = _provenance_refusal(prompt, first)
    if provenance is not None:
        return f"FORCE REFUSED for {key}: {provenance}. No grant written."
    if lane != "1":
        return f"FORCE REFUSED for {key}: LANE is {lane!r}, and FORCE is recorded only in a LANE=1 session."
    imc = _imc_module()
    target = imc.key_target(key)
    if target is None:
        return f"FORCE REFUSED for {key}: no repo maps to its prefix. No grant written."
    repo, number = target
    if not imc.is_home_repo(repo):
        return (f"FORCE REFUSED for {key}: {repo} is a cross-account repo, and FORCE fails closed "
                "there. No grant written.")
    grants = _force_module()
    head = None
    gate_binding = None
    if mode == "gate":
        refusal = _gate_module().read_refusal(sha_prefix)
        if refusal is None:
            return f"FORCE REFUSED for {key}: no precheck gate refusal has the id {sha_prefix}. No grant written."
        if str(refusal.get("session") or "") != str(session_id or ""):
            return (f"FORCE REFUSED for {key}: refusal {sha_prefix} was printed in another session. "
                    "No grant written.")
        if refusal.get("key") and str(refusal["key"]).upper() != key:
            return (f"FORCE REFUSED for {key}: refusal {sha_prefix} is {refusal['key']}'s, not {key}'s. "
                    "No grant written.")
        gate_binding = {"gate_tool": refusal.get("tool"), "gate_mode": refusal.get("mode"),
                        "arg_fp": refusal.get("fp"), "gate_refusal_id": sha_prefix}
        sha_prefix = None
    elif mode in ("reforge", "rebase"):
        # harmonic-forge#1422: a reforge binds the new head the reforged code
        # lands on, never one a pass or post-verdict check already reviewed
        # (F1419: a line bound to the reviewed 96f53c1 left the new head ungranted).
        # harmonic-forge#1756: a rebase binds the hand-resolved head, likewise new.
        try:
            reviewed = grants.reviewed_match(repo, number, sha_prefix or "")
        except Exception as exc:  # an unread receipt may hold the head
            # harmonic-forge#1422 sticky-wicket: one read, one file, its path named.
            return (f"FORCE REFUSED for {key}: {exc}, so {sha_prefix} cannot be shown "
                    "unreviewed. Repair what it names, then retype the line. No grant written.")
        if reviewed:
            binds = ("a reforge binds the new head the reforged code lands on" if mode == "reforge"
                     else "a rebase binds the hand-resolved head --rebase-verdict has not recorded")
            return (f"FORCE REFUSED for {key}: {sha_prefix} is {reviewed[:12]}, a head a preclose "
                    f"pass, post-verdict check or rebase verdict already reviewed; {binds}. "
                    "No grant written.")
    if mode not in ("reforge", "route", "ci-outage", "gate", "rebase"):
        # A reforge, route or ci-outage grant binds the head the operator typed;
        # that head may have no receipt (harmonic-forge#1174, #1244, #1565).
        head = grants.covered_head(repo, number)
        if not head:
            return (f"FORCE REFUSED for {key}: {repo}#{number} has no preclose receipt, so there is "
                    "no head to bind the force to. No grant written.")
    previous = grants.read_grant(key)
    grant = grants.write_pending(key, repo, number, head, reason, session_id, typed, now,
                                 mode=mode, sha_prefix=sha_prefix, gate=gate_binding,
                                 dry_run=dry_run)
    if dry_run:
        return DryRun(True, f"FORCE: would grant a {mode} grant for {key}.")
    bound = (head or sha_prefix or (gate_binding or {}).get("arg_fp") or "")[:12]
    replaced = ""
    if previous:
        replaced = (f" It replaces the {previous.get('mode') or 'plain'} grant at "
                    f"{str(previous.get('sha') or previous.get('sha_prefix') or '?')[:12]}.")
    after = {"route": "the merge", "ci-outage": "the AE at that SHA, beside its check-full receipt",
             "rebase": "`preclose_check.py --rebase-verdict` at that SHA"}.get(
        mode, "the non-force preflight and the --force run")
    releases = ""
    if mode == "gate":
        after = "the refused call, unchanged"
        releases = (f" It releases exactly one call: {refusal.get('tool')} {refusal.get('mode')} with "
                    f"arguments {json.dumps(refusal.get('canonical') or [])}.")
    return (f"FORCE: pending {mode} grant written for {key} at {bound} (single use, until "
            f"{_local_time(grant['expires_at'])}).{releases}{replaced} Next: `python3 tools/gh/force_grant.py record --key "
            f"{key}`, then {after} (harmonic-forge#1169, #1174, #1244, #1291).")


def _local_time(value: object) -> str:
    """`instance.local_time()` for a printed time (harmonic-forge#1951), imported
    lazily and never raising: a display helper must not break the hook."""
    try:
        settings = str(Path(__file__).resolve().parent.parent / "settings")
        if settings not in sys.path:
            sys.path.insert(0, settings)
        import instance
        return instance.local_time(value)
    except Exception:
        return str(value)


#: `PARK <KEY>[: <reason>]` (harmonic-forge#1281): FORCE's placement. It lets
#: this session remove an open issue's last task-list entry once
#: (`tasklist_hold._park_decide`). A lowercase or misplaced PARK is refused.
_PARK_RE = re.compile(r"^PARK[ \t]+([A-Za-z]\d{1,6})[ \t]*(?::[ \t]*(.*))?$")
_PARK_ANY_RE = re.compile(rf"^[\s{_ZERO_WIDTH}]*park\s+[A-Za-z]\d{{1,6}}\b", re.IGNORECASE)


def authorize_park(prompt: str, session_id: str | None, lane: str | None, now=None,
                   dry_run: bool = False):
    """Write a PARK grant (harmonic-forge#1281 AC1). Returns a receipt for
    `additionalContext`, or "" when no line looks like PARK. Every refusal
    says why and writes nothing. Never raises."""
    try:
        result = _authorize_park(prompt, session_id, lane, now, dry_run)
    except Exception as exc:  # fail closed: nothing written
        result = f"PARK REFUSED: the PARK check failed ({type(exc).__name__}: {exc}). No grant written."
    return _dry(result) if dry_run else result


def _authorize_park(prompt, session_id, lane, now, dry_run=False):
    head = directive_head(prompt)
    if head is None or not _PARK_ANY_RE.match(head[0]):
        return ""
    typed, placed = head
    first = 0
    match = _PARK_RE.match(typed) if placed else None
    if match is None:
        return ("PARK REFUSED: PARK is honored only as the prompt's first line, typed "
                "unindented and uppercase, as `PARK <KEY>` or `PARK <KEY>: <reason>`. "
                "No grant written.")
    key = match.group(1).upper()
    provenance = _provenance_refusal(prompt, first)
    if provenance is not None:
        return f"PARK REFUSED for {key}: {provenance}. No grant written."
    if not lane:
        return (f"PARK REFUSED for {key}: LANE is not set, and PARK applies only to a lane "
                "session's task list. No grant written.")
    sys.path.insert(0, str(Path(__file__).resolve().parent))
    import repos
    if not repos.key_match(key):
        return f"PARK REFUSED for {key}: no repo prefix matches it. No grant written."
    if key[1] == "0":
        # A task-list entry carries the issue number as written (`H2621`), and the hold
        # looks the grant up by that key, so `H02621` would mint a grant nothing can use.
        return (f"PARK REFUSED for {key}: write the issue number without leading zeros, "
                "as the task-list entry does. No grant written.")
    if not session_id:
        return (f"PARK REFUSED for {key}: the prompt carries no session id to bind the grant "
                "to. No grant written.")
    import park_grant
    grant = park_grant.write(key, session_id, typed, now, dry_run=dry_run)
    if dry_run:
        return DryRun(True, f"PARK: would grant {key}.")
    return (f"PARK: {key}'s open task-list entry may now be completed or deleted once in this "
            f"session (until {_local_time(grant['expires_at'])}).")


#: `RESUME [<letter>]` (harmonic-forge#1949): the operator's restart after
#: `/clear`, FORCE's placement. The letter is a repo's issue prefix (the F in
#: F1949), resolved through `projects.toml`, and it picks the resume note
#: except in Lane 3, which has one shared note. The letter changes nothing else: the belt's scope is `belt_plan.py`'s own (D15a), so the receipt
#: carries no belt argv (sticky-wicket REFORGE, operator Q8). It writes nothing,
#: and `grant_reference.py` returns the steps from
#: `rules/lane-tooling-reference.md` § `RESUME`, their only copy.
_RESUME_RE = re.compile(r"^RESUME(?:[ \t]+([A-Z]))?[ \t]*$")
#: A directive line that starts with the uppercase word `RESUME`, at any
#: indentation, as FORCE, PARK and UI match their keywords: an old-form
#: `RESUME forge`, an issue key, a lowercase letter or extra words
#: (`RESUME F: after clear`) are refused with the letter form named. The match
#: is case-sensitive, so plain English ("resume", "Resume it") and prose
#: ("Resume work on F1925") stay silent (harmonic-forge#1949 preclose pass 2:
#: a go-ahead never draws a refusal; reforge pass 2 #1: a malformed uppercase
#: line never ends in silence).
_RESUME_ANY_RE = re.compile(rf"^[\s{_ZERO_WIDTH}]*RESUME\b")
#: Ends every accepted receipt (harmonic-forge#2195): R-0419 and R-0432, restated
#: where the operator used to type it. A refusal never carries it.
_RESUME_REMINDER = ("Precheck everything, always. Try-fail is not acceptable. "
                    "Log every protocol failure when it happens.")


def _resume_projects() -> dict:
    """`{prefix: Project}` for every `projects.toml` entry that has a repo.
    Imported here, so an ordinary prompt never loads the manifest."""
    import manifest  # tools/onboard is on sys.path (module top)

    return {p.prefix.upper(): p for p in manifest.load() if p.repo}


def authorize_resume(prompt: str, lane: str | None, dry_run: bool = False):
    """The RESUME receipt (harmonic-forge#1949), or "" when no line looks like
    RESUME. Every refusal says why. Writes nothing and never raises."""
    try:
        result = _authorize_resume(prompt, lane, dry_run)
    except Exception as exc:  # nothing is written either way
        result = f"RESUME REFUSED: the RESUME check failed ({type(exc).__name__}: {exc})."
    return _dry(result) if dry_run else result


def _authorize_resume(prompt, lane, dry_run=False):
    head = directive_head(prompt)
    if head is None or not _RESUME_ANY_RE.match(head[0]):
        return ""
    typed, placed = head
    first = 0
    match = _RESUME_RE.match(typed) if placed else None
    if match is None:
        return ("RESUME REFUSED: RESUME is honored only as the prompt's first line, typed "
                "unindented and uppercase, as `RESUME` or `RESUME <letter>`, where the letter "
                "is the repo's issue prefix (the F in F1949).")
    provenance = _provenance_refusal(prompt, first)
    if provenance is not None:
        return f"RESUME REFUSED: {provenance}."
    letter = match.group(1)
    lane = (lane or "").strip()
    projects = _resume_projects()
    letters = ", ".join(sorted(projects))
    if letter is not None and letter not in projects:
        return (f"RESUME REFUSED: no repo in projects.toml has the issue prefix {letter}; "
                f"the letters are {letters}.")
    if lane == "1" and letter is None:
        return (f"RESUME REFUSED: Lane 1 sessions are split by repo; type RESUME <letter>, "
                f"one of {letters} (the letter picks the resume note).")
    if dry_run:
        return DryRun(True, f"RESUME: would resume {letter or 'this checkout'}.")
    project = projects.get(letter)
    if not lane:
        # The letter picks the note in every lane (harmonic-forge#1949 reforge pass 1 #3).
        mine = f" for {project.name}" if project else ""
        return (f"RESUME: resume note no-lane (the latest no-lane note{mine}); no belt. "
                f"{_RESUME_REMINDER}")
    if lane == "3":
        settings = str(Path(__file__).resolve().parent.parent / "settings")
        if settings not in sys.path:
            sys.path.insert(0, settings)
        import roots
        path = roots.under_projects("testplan", "lane3-resume.md")
        if path is None:
            note = ("unavailable: projects_root is not set; set it in instance.toml. "
                    "Say the queue could not be rebuilt; never report it as empty")
        else:
            note = str(path)
            if not path.is_file():
                note += (" is missing. Say the queue could not be rebuilt; "
                         "never report it as empty")
    else:
        note = f"{project.name if project else 'this checkout'} Lane {lane}"
    return (f"RESUME: resume note {note}; belt: run belt-and-suspenders per its skill. "
            f"{_RESUME_REMINDER}")


def authorize_scan(prompt: str, session_id: str | None, now=None, dry_run: bool = False):
    """Write a SCAN grant (harmonic-forge#1363 AC1). Returns a receipt for
    `additionalContext`, or "" when no line looks like SCAN. Every refusal says
    why and writes nothing. Never raises. PARK's checks in PARK's order, but no
    LANE requirement: a wayfinder run is a no-lane session."""
    try:
        result = _authorize_scan(prompt, session_id, now, dry_run)
    except Exception as exc:  # fail closed: nothing written
        result = f"SCAN REFUSED: the SCAN check failed ({type(exc).__name__}: {exc}). No grant written."
    return _dry(result) if dry_run else result


def _authorize_scan(prompt, session_id, now, dry_run=False):
    sys.path.insert(0, str(Path(__file__).resolve().parent))
    import scan_grant
    lines = prompt.splitlines()
    if not any(scan_grant.ANY_RE.match(line) for line in lines):
        return ""
    first = directive_line_index(lines)
    parsed = scan_grant.parse(lines[first]) if first is not None else "no first line"
    if isinstance(parsed, str):
        return f"SCAN REFUSED: {parsed}. No grant written."
    letter, scope, reason = parsed
    if first not in dict(directive_lines(prompt)):
        return (f"SCAN REFUSED for {letter} {scope}: a SCAN line inside a fenced block or "
                "blockquote is quotation. No grant written.")
    provenance = _provenance_refusal(prompt, first)
    if provenance is not None:
        return f"SCAN REFUSED for {letter} {scope}: {provenance}. No grant written."
    if not session_id:
        return (f"SCAN REFUSED for {letter} {scope}: the prompt carries no session id to bind "
                "the grant to. No grant written.")
    grant = scan_grant.write(letter, scope, session_id, lines[first], reason, now,
                             dry_run=dry_run)
    if dry_run:
        return DryRun(True, f"SCAN: would grant {letter} {scope}.")
    return (f"SCAN: {grant['repo']} {scope} may be scanned with tools/gh/bounded_scan.py in "
            f"this session until {_local_time(grant['expires_at'])}.")


#: `UI <KEY>[ <digest>]: <reason>` (harmonic-forge#1274): FORCE's shape and
#: placement. No token is a plan grant; one 12-64 hex token is a merge grant
#: bound to that digest prefix. Anything else gets its own refusal.
_UI_RE = re.compile(r"^UI[ \t]+([A-Za-z]\d{1,6})((?:[ \t]+[^ \t:]+)*?)[ \t]*:[ \t]*(.*)$")
_UI_ANY_RE = re.compile(rf"^[\s{_ZERO_WIDTH}]*ui\s+[A-Za-z]\d{{1,6}}\b", re.IGNORECASE)
#: `UI <KEY> drop[: <reason>]` (harmonic-forge#1453): the operator removes a key's
#: pending grants. Matched before `_UI_RE`, so it never reaches the digest parse.
_UI_DROP_RE = re.compile(r"^UI[ \t]+([A-Za-z]\d{1,6})[ \t]+drop(?:[ \t]*:[ \t]*(.*))?$")


def _ui_module():
    sys.path.insert(0, str(Path(__file__).resolve().parent.parent / "gh"))
    import ui_grant

    return ui_grant


def authorize_ui(prompt: str, session_id: str | None, lane: str | None, now=None,
                 dry_run: bool = False):
    """Write a PENDING UI grant (harmonic-forge#1274 AC3). It approves nothing
    until `ui_grant.py record` posts its public record. Returns a receipt for
    `additionalContext`, or "" when no line looks like UI. Every refusal says
    why and writes nothing. Never raises."""
    try:
        result = _authorize_ui(prompt, session_id, lane, now, dry_run)
    except Exception as exc:  # fail closed: nothing written
        result = f"UI REFUSED: the UI check failed ({type(exc).__name__}: {exc}). No grant written."
    return _dry(result) if dry_run else result


def _authorize_ui(prompt, session_id, lane, now, dry_run=False):
    head = directive_head(prompt)
    if head is None or not _UI_ANY_RE.match(head[0]):
        return ""
    typed, placed = head
    first = 0
    drop = _UI_DROP_RE.match(typed) if placed else None
    if drop is not None:
        return _drop_ui(prompt, first, drop.group(1).upper(), lane, dry_run)
    match = _UI_RE.match(typed) if placed else None
    if match is None:
        return ("UI REFUSED: UI is honored only as the prompt's first line, typed unindented "
                "and uppercase, as `UI <KEY>: <reason>` or `UI <KEY> <digest>: <reason>`. "
                "No grant written.")
    key, reason = match.group(1).upper(), match.group(3).strip()
    grants = _ui_module()
    tokens = match.group(2).split()
    if len(tokens) > 1:
        return (f"UI REFUSED for {key}: a UI line takes at most one digest: `UI {key} <digest>: "
                "<reason>`. No grant written.")
    digest = tokens[0].lower() if tokens else None
    if digest is not None and not grants.DIGEST_PREFIX_RE.match(digest):
        return (f"UI REFUSED for {key}: {tokens[0]!r} is not a 12-64 character hex digest (the "
                "one `ui_version.py diff` prints). No grant written.")
    mode = "merge" if digest else "plan"
    if not reason:
        return f"UI REFUSED for {key}: the reason is empty. No grant written."
    provenance = _provenance_refusal(prompt, first)
    if provenance is not None:
        return f"UI REFUSED for {key}: {provenance}. No grant written."
    if lane != "1":
        return f"UI REFUSED for {key}: LANE is {lane!r}, and UI is recorded only in a LANE=1 session."
    imc = _imc_module()
    target = imc.key_target(key)
    if target is None:
        return f"UI REFUSED for {key}: no repo maps to its prefix. No grant written."
    repo, number = target
    if not imc.is_home_repo(repo):
        return (f"UI REFUSED for {key}: {repo} is a cross-account repo, and UI fails closed "
                "there. No grant written.")
    entry, replaced = grants.write_pending(key, repo, number, mode, digest, reason, session_id,
                                           typed, now, dry_run=dry_run)
    if dry_run:
        return DryRun(True, f"UI: would grant a {mode} grant for {key}.")
    bound = f" at digest {digest[:12]}" if digest else ""
    note = ""
    if replaced:
        was = f" at {str(replaced.get('digest'))[:12]}" if mode == "merge" else ""
        note = f" It replaces the earlier {replaced.get('status')} {mode} grant{was}."
    if mode == "plan":
        return (f"UI: pending plan grant written for {key}, to be recorded on {repo}#{number}, "
                f"letting a handoff declare a UI change (approves no merge); pending, will post: "
                f"no expiry. It is recorded by the next `l1_post.py` handoff on {key} or Lane 1's "
                f"belt sweep (`ui_grant.py sweep`); `UI {key} drop` removes it "
                f"(harmonic-forge#1453).{note}")
    return (f"UI: pending merge grant written for {key}{bound}, to be recorded on the one open "
            "PR naming the key whose head digest starts with it; the PR's required "
            f"`ui-approval` status then passes for that digest; pending until "
            f"{_local_time(entry['expires_at'])}.{note} Next: `python3 tools/gh/ui_grant.py record --key "
            f"{key}` posts its public record (harmonic-forge#1274).")


def _drop_ui(prompt: str, first: int, key: str, lane, dry_run: bool = False):
    """`UI <KEY> drop`: the same checks, in the same order, as a grant line."""
    if first not in dict(directive_lines(prompt)):
        return "UI REFUSED: a UI line inside a fenced block or blockquote is quotation. Nothing dropped."
    provenance = _provenance_refusal(prompt, first)
    if provenance is not None:
        return f"UI REFUSED for {key}: {provenance}. Nothing dropped."
    if lane != "1":
        return f"UI REFUSED for {key}: LANE is {lane!r}, and UI is handled only in a LANE=1 session."
    if _imc_module().key_target(key) is None:
        return f"UI REFUSED for {key}: no repo maps to its prefix. Nothing dropped."
    if dry_run:  # harmonic-forge#1639: the drop itself is the write, so stop before it.
        return DryRun(True, f"UI: would drop {key}'s pending grants.")
    ui = _ui_module()
    try:
        removed, notes = ui.drop_pending(key)
    except ui.RecordRefused as exc:  # a post in flight; the drop makes no network call (P2)
        return f"UI REFUSED for {key}: {exc}. Nothing dropped."
    note = "".join(f" {text}." for text in notes)
    if not removed:
        if notes:
            return f"UI DROP for {key}:{note}"
        return f"UI DROP: {key} had no pending UI grant; nothing changed. A recorded grant stays."
    return (f"UI DROP: removed {key}'s pending {' and '.join(removed)} grant"
            f"{'s' if len(removed) > 1 else ''}; a recorded grant stays (harmonic-forge#1453).{note}")


#: harmonic-forge#1188 AC7/AC8: the fixed operator->lane trigger vocabulary
#: (rules/lane-shorthand.md "Operator -> lane triggers"), at a line start. The
#: issue comes only from the trigger's own key, never from other prompt text.
_ATTRIB_TRIGGER_RE = re.compile(
    r"^[ \t]*(Plan|Implement|Fix|Spec|AE|close|Blueprint)[ \t]+([A-Za-z])(\d{1,6})\b")
_ATTRIB_TRIGGER_LANE = {"Plan": "2", "Implement": "2", "Fix": "2", "Spec": "3",
                        "AE": "1", "close": "1", "Blueprint": "1"}
#: harmonic-forge#1188 amendment 1: a belt event names its repo, issue and lane
#: in fixed fields (`watch_lane_posts.py`'s `<owner>/<repo>#<n> queued-for-l<N>`),
#: so belt-driven work gets its own sidecar line instead of inheriting the
#: previous trigger's issue. Structured fields only, never free text.
_ATTRIB_BELT_RE = re.compile(
    r"^[ \t]*(?:<event>)?[ \t]*([A-Za-z0-9_.-]+/[A-Za-z0-9_.-]+)#(\d{1,6})[ \t]+queued-for-l([123])\b")
#: Belt and harness-injected prompts are not operator attention (AC11).
#: "This session is being continued" is the harness's post-compaction prompt.
_NON_HUMAN_PREFIXES = ("<task-notification", "<system-reminder", "<local-command", "<command-",
                       "This session is being continued")
#: A headless `claude -p` session (te-runner agent, cross-family reviewer,
#: research agent) has no operator at its prompt; transcripts show it as
#: `entrypoint` sdk-*, against `cli` for an interactive session.
_HEADLESS_ENTRYPOINT = "sdk-"
_TRANSCRIPT_TAIL_BYTES = 262144


def _telemetry_attrib():
    sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "telemetry"))
    import attrib
    return attrib


def record_attribution(prompt: str, session_id, lane, doc_text: str, transcript_path=None) -> int:
    """Append one sidecar line per recognized lane trigger, with the transcript
    holding the prompt as the audit's evidence (AC10). Returns lines written."""
    attrib = _telemetry_attrib()
    written = 0
    stripped = prompt.lstrip()
    # 1188 preclose passes 1-2: an allowlist, not a denylist. A belt line counts
    # only inside a notification's own body; an operator trigger only as the
    # first non-blank line of an interactive (non-sdk) prompt that carries no
    # notification at all (R-0117's first-line rule). Nothing else attributes.
    if os.environ.get("CLAUDE_CODE_ENTRYPOINT", "").startswith(_HEADLESS_ENTRYPOINT):
        return 0
    if stripped.startswith("<task-notification"):
        body = stripped.split("</task-notification>", 1)[0]
        for line in body.splitlines():
            belt = _ATTRIB_BELT_RE.match(line)
            if belt and attrib.append(session_id, f"{belt.group(1)}#{belt.group(2)}",
                                      lane or belt.group(3), None, "belt:queued",
                                      transcript_path=transcript_path):
                written += 1
        return written
    if stripped.startswith(_NON_HUMAN_PREFIXES) or "<task-notification" in prompt:
        return 0
    first = next((line for line in prompt.splitlines() if line.strip()), "")
    m = _ATTRIB_TRIGGER_RE.match(first)
    if not m:
        return 0
    prefixes = parse_repo_prefixes(doc_text)
    repo = STRIP_MARKDOWN.sub("", prefixes.get(m.group(2).upper(), ("", ""))[0]).strip()
    if "/" in repo and attrib.append(session_id, f"{repo}#{m.group(3)}",
                                     lane or _ATTRIB_TRIGGER_LANE[m.group(1)], None,
                                     f"shorthand:{m.group(1)}", transcript_path=transcript_path):
        written += 1
    return written


def _last_lead(transcript_path) -> tuple:
    """(ts, bytes) of the last assistant text in the transcript tail -- sizes
    and times only; no text is kept."""
    path = Path(str(transcript_path or ""))
    if not path.is_file():
        return None, 0
    with path.open("rb") as handle:
        handle.seek(max(path.stat().st_size - _TRANSCRIPT_TAIL_BYTES, 0))
        tail = handle.read().decode("utf-8", errors="replace").splitlines()
    for raw in reversed(tail):
        try:
            rec = json.loads(raw)
        except ValueError:
            continue
        if not isinstance(rec, dict) or rec.get("type") != "assistant":
            continue
        content = (rec.get("message") or {}).get("content")
        size = sum(len(str(c.get("text", "")).encode("utf-8")) for c in content or []
                   if isinstance(c, dict) and c.get("type") == "text") if isinstance(content, list) else 0
        if size:
            return rec.get("timestamp"), size
    return None, 0


def record_attention(prompt: str, payload: dict) -> bool:
    """One operator-attention line per human prompt (AC11, unvalidated)."""
    if prompt.lstrip().startswith(_NON_HUMAN_PREFIXES):
        return False
    if os.environ.get("CLAUDE_CODE_ENTRYPOINT", "").startswith(_HEADLESS_ENTRYPOINT):
        return False
    session_id = str(payload.get("session_id") or "")
    if not re.match(r"^[A-Za-z0-9._-]{1,128}$", session_id):
        return False
    now = datetime.now(timezone.utc)
    last_ts, lead = _last_lead(payload.get("transcript_path"))
    gap = 0.0
    if isinstance(last_ts, str):
        try:
            gap = max((now - datetime.fromisoformat(last_ts.replace("Z", "+00:00"))).total_seconds(), 0.0)
        except ValueError:
            gap = 0.0
    if not os.environ.get("HARMONIC_FORGE_ATTENTION_DIR") and _telemetry_attrib().under_test():
        return False  # a test never writes the operator's real attention lines
    base = Path(os.environ.get("HARMONIC_FORGE_ATTENTION_DIR")
                or Path.home() / ".claude" / "state" / "attention").expanduser()
    base.mkdir(parents=True, exist_ok=True)
    # Reforge pass 2: microseconds, so two prompts in one second stay distinct.
    line = {"ts": now.strftime("%Y-%m-%dT%H:%M:%S.%fZ"), "session_id": session_id,
            "gap_s": round(gap, 1), "lead_bytes": lead}
    with (base / f"{session_id}.jsonl").open("a", encoding="utf-8") as handle:
        handle.write(json.dumps(line, sort_keys=True) + "\n")
    return True


def main() -> None:
    # harmonic-forge#1663 (operator D90): first, so every grant step below runs
    # armed. A refused overlay read is a BaseException, so no `except Exception`
    # here turns it into an empty receipt: the hook exits non-zero instead.
    manifest_overlay.refuse_reads("expand_lane_shorthand.main")
    try:
        payload = json.load(sys.stdin)
        prompt = payload.get("prompt", "")
    except Exception:
        return
    if not isinstance(prompt, str) or not prompt:
        return
    # harmonic-forge#502 AC1/AC5: BEFORE the doc read. It used to sit after a
    # try/except whose `return` fires when `rules/lane-shorthand.md` is
    # momentarily absent -- mid-rebase in the main checkout, say -- which
    # silently skipped authorization entirely. That is the original defect
    # exactly: BATCH typed, nothing created, no signal.
    try:
        # harmonic-forge#1063: the grant records this prompt's session, so
        # block_batch_stop holds only the session that authorized it.
        batch_receipt = authorize_batch(prompt, session_id=payload.get("session_id"))
    except Exception:
        batch_receipt = ""
    # harmonic-forge#895: after BATCH, never instead of it. IMC reads its
    # labels outside the R-0212 re-read budget below.
    try:
        imc_receipt = authorize_imc(prompt, payload.get("session_id"), os.environ.get("LANE"))
    except Exception:
        imc_receipt = ""
    if imc_receipt:
        batch_receipt = " ".join(p for p in (batch_receipt, imc_receipt) if p)
    # harmonic-forge#1169: FORCE writes only a pending grant; it mints nothing
    # BATCH or IMC own, so it sits beside them and never replaces either.
    try:
        force_receipt = authorize_force(prompt, payload.get("session_id"), os.environ.get("LANE"))
    except Exception:
        force_receipt = ""
    if force_receipt:
        batch_receipt = " ".join(p for p in (batch_receipt, force_receipt) if p)
    # harmonic-forge#1281: the PARK grant, beside FORCE; it mints nothing the
    # other first-line grants own.
    try:
        park_receipt = authorize_park(prompt, payload.get("session_id"), os.environ.get("LANE"))
    except Exception:
        park_receipt = ""
    if park_receipt:
        batch_receipt = " ".join(p for p in (batch_receipt, park_receipt) if p)
    # harmonic-forge#1949: the RESUME receipt, beside PARK; it writes nothing.
    try:
        resume_receipt = authorize_resume(prompt, os.environ.get("LANE"))
    except Exception:
        resume_receipt = ""
    if resume_receipt:
        batch_receipt = " ".join(p for p in (batch_receipt, resume_receipt) if p)
    # harmonic-forge#1274: the UI grant, beside FORCE; it mints nothing the
    # other first-line grants own.
    try:
        ui_receipt = authorize_ui(prompt, payload.get("session_id"), os.environ.get("LANE"))
    except Exception:
        ui_receipt = ""
    if ui_receipt:
        batch_receipt = " ".join(p for p in (batch_receipt, ui_receipt) if p)
    # harmonic-forge#1363: the SCAN grant, beside PARK; it mints nothing the
    # other first-line grants own, and needs no LANE.
    try:
        scan_receipt = authorize_scan(prompt, payload.get("session_id"))
    except Exception:
        scan_receipt = ""
    if scan_receipt:
        batch_receipt = " ".join(p for p in (batch_receipt, scan_receipt) if p)
    # harmonic-forge#2150: a typed `/release X.Y` approves that release's own merge.
    try:
        import release_grant
        release_receipt = release_grant.authorize(prompt, payload.get("cwd"), payload.get("session_id"))
    except Exception:
        release_receipt = ""
    if release_receipt:
        batch_receipt = " ".join(p for p in (batch_receipt, release_receipt) if p)
    # harmonic-forge#1188 AC8: attribution and attention ride on this hook and
    # never fail it; each sits in its own try.
    try:
        record_attribution(prompt, payload.get("session_id"), os.environ.get("LANE"),
                           DOC_PATH.read_text(encoding="utf-8"), payload.get("transcript_path"))
    except Exception:
        pass
    try:
        record_attention(prompt, payload)
    except Exception:
        pass
    _FETCHED.clear()
    try:
        doc_text = "" if _machine_written(prompt) else DOC_PATH.read_text(encoding="utf-8")
        expanded = annotate(prompt, doc_text) if doc_text else prompt
        refs = collect_live_issue_refs(prompt, doc_text) if doc_text else []
        try:
            refs = [ref for ref in refs if _manifest_scope().home_project(ref[0])]
        except Exception:  # the expansion still prints; nothing is fetched
            refs = []
    except Exception:
        # Fail open (AC2): never block the operator's message on a doc
        # or parse problem. The BATCH receipt above survives this.
        expanded, refs = prompt, []
    if expanded == prompt and not refs and not batch_receipt:
        return
    context_parts = []
    if batch_receipt:
        context_parts.append(batch_receipt)
    if expanded != prompt:
        context_parts.append(_EXPANSION_HEAD + expanded)
    fetched: list = []
    fetch_refs, skipped_refs = refs[:_MAX_LIVE_FETCHES], refs[_MAX_LIVE_FETCHES:]
    if refs:
        live_blocks = []
        for repo, number in fetch_refs:
            try:
                block = fetch_issue_context(repo, number)
            except Exception:
                block = None
            fetched.append(((repo, number), block or None))
            live_blocks.append(block or _failed_block((repo, number)))
        for repo, number in skipped_refs:
            live_blocks.append(
                f"### {repo}#{number}\n(not fetched -- more than "
                f"{_MAX_LIVE_FETCHES} issue references in one prompt; "
                f"re-read this one manually before acting)"
            )
        context_parts.append(_REREAD_HEAD + "\n\n".join(live_blocks))
    context = "\n\n".join(context_parts)
    if len(context) > _TOTAL_CHAR_CAP:
        context = _fit(batch_receipt, expanded if expanded != prompt else "", fetched, skipped_refs)
    print(json.dumps({
        "hookSpecificOutput": {
            "hookEventName": "UserPromptSubmit",
            "additionalContext": context,
        }
    }))


if __name__ == "__main__":
    main()
