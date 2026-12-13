"""The lane-comment grammar: markers, headings and the admit/block readers
(harmonic-forge#1592).

Moved verbatim from `watch_lane_posts.py`, which is operator-side (the belt),
so the core tools that read a comment's lane and kind (`_carry_forward`,
`_retest`, `check_lane3_ready`, `l2_post`, `post_lane_discussion`,
`sticky_receipt`, `lane1_rebase`) never import the belt. `watch_lane_posts`
re-imports every name, so its own calls are unchanged. Core imports only.
"""
import re
import subprocess
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
import footer_digest  # noqa: E402
import gate_ci  # noqa: E402
import markdown_strip  # noqa: E402
from retired_artifacts import RETIRED_ARTIFACTS  # noqa: E402

#: The full marker text, not just its `kind=` field (harmonic-forge#583) --
#: `posted-by` has to be extracted from the SAME matched span, the same way
#: `fetch_lane1_context.py`'s `is_lane1_comment` already scopes its field
#: regexes to one matched marker rather than `.search()`-ing the whole body
#: (harmonic-forge#269): scoping only the kind lookup and leaving
#: `posted-by` unscoped would reopen exactly that hole one field over.
_MARKER_RE = re.compile(r"<!--\s*l1-post\s+v\d+;.*?-->", re.DOTALL)
_KIND_RE = re.compile(r"kind=([\w-]+)")
_POSTED_BY_RE = re.compile(r"posted-by=([\w-]+)")
#: harmonic-forge#583 AC1/AC2. `l2_post.py` now stamps this same marker on
#: every kind it posts -- so the marker's mere presence no longer implies
#: Lane 1 the way it safely could before. `posted-by`, when present, says
#: which lane actually posted; ABSENT is the backward-compatibility case
#: (every marker minted before this landed, Lane 1's entire historical
#: corpus, carries no `posted-by` at all) and an unrecognized value both
#: default to `l1` -- do not raise or treat either as unclassifiable, that
#: default IS the contract that keeps the pre-#583 corpus reading the same.
_POSTED_BY_LANE = {"LANE2": "l2", "LANE3": "l3"}
#: `L2[A-Z]` catches the status-transition headings (`L2S`/`L2D`/`L2B`).
#: `L2 Finding` (harmonic-forge#571) is a distinct alternative, not a widened
#: character class, precisely so it stays visible to this belt without ever
#: being confused for a status transition by anything reading `L2[A-Z]`.
#: Still matches a legacy `## L2P` comment from before the harmonic-forge#583
#: rename (AC8) -- `L2[A-Z]` never depended on which letter, and no
#: historical body is rewritten.
_L2_HEADING_RE = re.compile(r"^##\s+(?:L2[A-Z]\b|L2 Finding\b)")
_L3_HEADING_RE = re.compile(r"^##\s+(L3\b|Lane 3\b)")
#: The `## L2D` heading, for the same markerless-fallback reason as
#: `_L2_FINDING_RE` above -- harmonic-forge#583 AC4's belt-completion signal
#: needs to recognize a completion whether it classified via the marker
#: (`detail == "completion"`) or, for a comment posted before #583 landed,
#: via this heading fallback.
_L2_COMPLETION_RE = re.compile(r"^##\s+L2D\b")


def _is_l2_completion(lane: str, detail: str) -> bool:
    """The `completion`-kind analogue of `_is_l2_finding` above, for
    harmonic-forge#583 AC4's branch-ahead-without-completion check."""
    return lane == "l2" and (detail == "completion" or _L2_COMPLETION_RE.match(detail) is not None)


_REMOTE_REPO_RE = re.compile(r"github\.com[:/](?P<repo>[\w.-]+/[\w.-]+?)(?:\.git)?$")


#: Any `Lane 3 Gate Results` heading the posting tool accepts (`#{1,4}`, no
#: verdict required -- `post_lane_discussion.py`), so a markerless gate report
#: is still recognized as one.
_GATE_RESULT_HEADING = re.compile(r"^ {0,3}#{1,6}[ \t]+Lane 3 Gate Results\b", re.IGNORECASE)


def _is_gate_report(detail: str, body: str) -> bool:
    """Is this comment a Lane 3 gate report? One answer for both channels
    (sticky-wicket PATCH, epoch 2 pass 2): a `kind=gate-result` footer, or a
    `Lane 3 Gate Results` heading as the detail or on ANY visible line of the
    body (matching `gate_ci.looks_like_a_gate_report`, #1103 reforge fix 5),
    whatever the footer's kind. 74 of 98 real gate reports carry
    no gate-result footer (`post_lane_discussion.py`), and
    `mise run lane-comment` stamps `kind=discussion` by default."""
    if detail == "gate-result" or _GATE_RESULT_HEADING.match(detail):
        return True
    return any(_GATE_RESULT_HEADING.match(line)
               for line in _strip_quoted(body).splitlines())


def _run_git(worktree: str, *args: str) -> str | None:
    try:
        result = subprocess.run(["git", "-C", worktree, *args],
                                capture_output=True, text=True)
    except (OSError, UnicodeDecodeError):  # harmonic-forge#1416: an unreadable git reads as "could not check"
        return None
    if result.returncode != 0:
        return None
    return result.stdout.strip()


def _worktree_repo(worktree: str) -> str | None:
    url = _run_git(worktree, "remote", "get-url", "origin")
    if not url:
        return None
    match = _REMOTE_REPO_RE.search(url)
    return match.group("repo") if match else None


def _strip_quoted(body: str) -> str:
    """`body` without code blocks or `>` quote lines."""
    return markdown_strip.visible_text(body)


def _own_marker(body: str) -> str | None:
    """The comment's own footer: the LAST `l1-post` marker once fenced
    blocks and `>` quote lines are removed. The one reader `_classify` (the
    kind) and `_queue_owes` (`plan-first`) share, so a quoted older footer can
    never set either (sticky-wicket PATCH, epoch 2).

    harmonic-forge#1358 (operator rulings C, then A): the visible markers are
    walked last to first, and the first whose own `body-sha256` verifies
    against the text above it (or that carries none) is the comment's own. A
    footer copied after an unclosed fence no longer verifies, so the real
    footer before it wins; None only when no visible marker verifies."""
    markers = _visible_markers(body)
    for i in range(len(markers) - 1, -1, -1):
        match = markers[i]
        # Sticky-wicket PATCH: only the last marker may verify by carrying no
        # digest; an earlier one the walk-back reaches must carry one that
        # verifies, so a digestless example marker is never read as own.
        if i < len(markers) - 1 and not footer_digest.has_digest(match.group(0)):
            continue
        if footer_digest.marker_verifies(body, match.start(), match.group(0)):
            return match.group(0)
    return None


def _visible_markers(body: str) -> list[re.Match]:
    """Every `l1-post` marker in `body` lying wholly inside text
    `markdown_strip.visible_text` keeps (not fenced, indented or quoted), as
    matches on the original body so their positions are real."""
    merged: list[list[int]] = []
    for start, end in markdown_strip.kept_spans(body):
        if merged and merged[-1][1] == start:
            merged[-1][1] = end
        else:
            merged.append([start, end])
    return [m for m in _MARKER_RE.finditer(body)
            if any(a <= m.start() and m.end() <= b for a, b in merged)]


def unverified_marker(body: str) -> str | None:
    """The last visible marker, verified or not (harmonic-forge#1358). Only
    `sticky_receipt` reads it, to keep counting an edited Lane 1 rework as a
    round (operator ruling 2026-11-13); every other reader uses `_own_marker`."""
    markers = _visible_markers(body)
    return markers[-1].group(0) if markers else None


def _comment_unedited(comment: dict) -> bool:
    """GitHub's own record shows the comment unedited (`_carry_forward.unedited`,
    harmonic-forge#1694 D108). Fails closed. The one signal an author cannot
    forge: a `body-sha256` is computed by the author."""
    import _carry_forward  # noqa: PLC0415 -- a sibling; lazy, it imports the gate readers
    return _carry_forward.unedited(comment)


def grants(comment: dict, lane: str, kind: str) -> bool:
    """harmonic-forge#1694 reforge (operator D146): may this comment GRANT,
    i.e. admit a branch or clear a block, as a `kind` post by `lane`? Strict.

    THE RULE (sticky-wicket issuecomment-7368139134): every admit or clear
    decision reads `grants`; every block decision reads `may_be`. One strict
    reader for both made every block fail open. The one named exception is
    `check_lane3_ready`'s AC5 gate-ran test, which keeps its own stricter
    `kind=gate-result` reader and fails closed (a fresh AE at the head).

    True only when the comment's OWN marker (`_own_marker`: visible, walked
    back until one verifies; the last may carry no digest, as `l2_post` and
    `post_lane_discussion` write, but a digest present must verify) names
    `kind` with a `posted-by` that maps to `lane`, never the heading fallback,
    and GitHub shows the comment unedited. For `kind="gate-result"` (D147) an
    own `kind=discussion; posted-by=LANE3` marker counts too when the body is
    a gate report (`_is_gate_report`): 74 of 98 real gate reports carry it."""
    body = comment.get("body") or ""
    marker = _own_marker(body)
    if not marker:
        return False
    kind_match = _KIND_RE.search(marker)
    if not kind_match:
        return False
    posted_by_match = _POSTED_BY_RE.search(marker)
    own_lane = _POSTED_BY_LANE.get(posted_by_match.group(1) if posted_by_match else None, "l1")
    own_kind = kind_match.group(1)
    if own_lane != lane:
        return False
    if own_kind != kind and not (
            kind == "gate-result" and lane == "l3" and own_kind == "discussion"
            and _is_gate_report(own_kind, body)):
        return False
    return _comment_unedited(comment)


def may_be(comment: dict, kind: str) -> bool:
    """harmonic-forge#1694 reforge (operator D146): MIGHT this comment be a
    `kind` post? Permissive; every block decision reads it (see `grants`).

    True when any visible marker (`_visible_markers`: not fenced, indented or
    quoted; verified or not, edited or not) names `kind`.

    For `kind="gate-result"` (epoch-1 sticky-wicket PATCH,
    issuecomment-7370347246, amended AC1) it is also true for any body the
    platform's own visible-text recognizer calls a gate report: a `Lane 3
    Gate Results` heading (`_is_gate_report`, `gate_ci.looks_like_a_gate_report`)
    or a `## L3P`/`## L3F` token (`gate_ci.GATE_TOKEN`), whatever its
    `posted-by` or none, so `may_be` is never narrower than the platform.
    Precedence: a comment whose own marker GRANTS as another kind (not
    `gate-result` or `discussion`) is read as that kind, so a granting L2D,
    rework or retest quoting a gate heading clears rather than blocks."""
    body = comment.get("body") or ""
    if kind == "gate-result":
        own = _own_marker(body)
        own_kind = _KIND_RE.search(own) if own else None
        if own_kind and own_kind.group(1) not in ("gate-result", "discussion"):
            posted_by = _POSTED_BY_RE.search(own)
            own_lane = _POSTED_BY_LANE.get(posted_by.group(1) if posted_by else None, "l1")
            if grants(comment, own_lane, own_kind.group(1)):
                return False
    markers = [m.group(0) for m in _visible_markers(body)]
    for marker in markers:
        found = _KIND_RE.search(marker)
        if found and found.group(1) == kind:
            return True
    if kind != "gate-result":
        return False
    found = _classify(body)
    return (_is_gate_report(found[1] if found else "", body)
            or gate_ci.looks_like_a_gate_report(body)
            or gate_ci.GATE_TOKEN.search(markdown_strip.visible_text(body)) is not None)


def _classify(body: str) -> tuple[str, str] | None:
    """Returns `(lane, detail)` -- `detail` is the `kind=` value when a
    marker is present, or the matched heading text for a markerless l2/l3
    post -- or `None` if unclassifiable.

    The marker is checked before the heading (harmonic-forge#583): every
    lane's posting tool stamps one now, so it is the reliable, exact signal
    whenever present, and `posted-by` (when present) says which lane
    actually posted -- see `_POSTED_BY_LANE` above for the default that
    keeps every marker minted before this landed reading as `l1`, unchanged.
    The heading-match fallback below exists ONLY for the historical corpus
    posted before this landed (AC5) -- keep it; a comment already posted
    does not retroactively gain a marker.

    The marker search runs against the body with fenced code blocks
    stripped (`_strip_fenced_blocks`, R-0334) -- a marker quoted as
    evidence inside a fence must never be read as a real transition. The
    heading check below intentionally still uses the RAW body's first
    line: a heading is only ever meaningful as literally the first line of
    a real post, and no legitimate heading is fenced."""
    marker = _own_marker(body)
    if marker:
        kind_match = _KIND_RE.search(marker)
        if kind_match:
            kind = kind_match.group(1)
            posted_by_match = _POSTED_BY_RE.search(marker)
            posted_by = posted_by_match.group(1) if posted_by_match else None
            return _POSTED_BY_LANE.get(posted_by, "l1"), kind
    headline = _mark_retired_tokens(body.strip().split("\n", 1)[0])
    if _L2_HEADING_RE.match(headline):
        return "l2", headline
    if _L3_HEADING_RE.match(headline) or _GATE_RESULT_HEADING.match(headline):
        # harmonic-forge#1099 (preclose survivor 3): any heading level
        # `_is_gate_report` accepts is a Lane 3 post, so a markerless FAIL
        # under `#`, `###` or `####` reaches Lane 1 too.
        return "l3", headline
    return None


#: Retired lane tokens, and what replaced them. Read from the same registry
#: `gh_issue.py` checks issue bodies against (harmonic-forge#379) rather than
#: restated -- a second list is the drift this repo keeps paying for.
_RETIRED_TOKEN_RE = re.compile(
    r"\b(" + "|".join(re.escape(k) for k in RETIRED_ARTIFACTS
                      if re.fullmatch(r"L[123][A-Z]", k)) + r")\b"
) if any(re.fullmatch(r"L[123][A-Z]", k) for k in RETIRED_ARTIFACTS) else None


def _mark_retired_tokens(headline: str) -> str:
    """Annotate a retired lane token rather than reproducing it bare.

    harmonic-forge#609. The emitter stopped producing `L2P` at #583, but
    historical comments still carry it and this function renders a comment's
    first line straight into the lane's task display -- where it reads as
    current, because nothing said otherwise. An operator saw exactly that and
    had to correct Lane 1 by hand.

    Marking, not rewriting: the comment is an accurate record of what was
    posted in 2026-08 and must not be falsified. `## L2P` becomes
    `## L2P [retired -> L2S]`, which keeps the quote and stops the display
    teaching a token that no longer exists.
    """
    if _RETIRED_TOKEN_RE is None:
        return headline
    def _replace(match: re.Match) -> str:
        token = match.group(1)
        note = RETIRED_ARTIFACTS.get(token, "")
        successors = re.findall(r"`(L[123][A-Z])`", note)
        if not successors:
            return f"{token} [retired]"
        # " or ", not " -> ": L2P was replaced by a CHOICE between two tokens
        # (L2S for a plan, L2D for a completion), not by a sequence.
        return f"{token} [retired -> {' or '.join(successors)}]"
    return _RETIRED_TOKEN_RE.sub(_replace, headline)
