#!/usr/bin/env python3
"""Stop hook: report a lane artifact posted on a `deep` issue from a model
that is not high-tier (harmonic-forge#656 AC5).

The backstop behind `tier_model_trigger_check.py`. That hook blocks at the
moment work is assigned; this one catches what got through anyway -- a
trigger phrased in a way the parser missed, a check skipped by `LANE_MODEL`,
or a post on an issue the prompt never named. It fires after the work is
done, so it cannot prevent anything; it guarantees the operator sees it.

Reads the current turn from `transcript_path` (back to the last real prompt,
bounded like every other transcript read in this directory) and collects the
turn's post **receipts** (harmonic-forge#843 reforge): the comment URL a
sanctioned poster prints, read from the Bash `tool_result` it landed in. The
URL names the repo and issue exactly, so no command-text parser decides where a
post went. A receipt counts only when all three hold (NC1): the result belongs
to a Bash call; that call's command names a poster; and the URL is on that
poster's own receipt line (or is the whole stdout of a bare `gh` post). Reads
that merely quote a comment URL -- a `Read`, `fetch_lane1_context.py`, `gh api
.../comments`, `l1_post.py`'s own `[check-lane3-ready]` lines -- never count.
For each posted `(repo, issue)` it reads the board Tier fresh (`ttl=0`) and,
for `deep`, compares the model that made the call (that assistant entry's
`message.model`, else `session_model.current_model`).

Residual, recorded by the operator's ruling: a post whose output never lands in
this turn's `tool_result` (a backgrounded call) yields no receipt.

Threat model (harmonic-forge#1690 AC1, operator ruling 2026-12-14): good-faith
for text-derived receipts. Every receipt is read from command and output text,
so an author who controls that text can hide a post from this reader (or from
any text reader): word a test run into the command, print no receipt line,
post through `curl`. The backstop catches the honest mistake, not the evasion.
The structural alternative is a receipt source the author does not write: the
gh shim appending each post's repo, issue, exit status and URL to a session
ledger (harmonic-forge#1941, in `Later`). The same limit leaves one accepted
residual (operator Q9, issue comment 7720273909): a call that runs both tests
and a named poster also reads the tests' fixture receipt lines, because the
output is not split by segment.

`posted_targets` (command text) was the downshift reminder's suppression hint;
that reminder was retired in harmonic-forge#1777, and no hook reads it now.

The transcript read is bounded (`_SCAN_MAX_BYTES`). When the bound is hit
before the start of the turn, the report says so ("backstop scan truncated"),
because a post made early in a long turn was otherwise silently unchecked.

**Never blocks.** A Stop `block` forces Claude to continue rather than handing
control to the operator, which is the opposite of what a report is for. Output
is a `systemMessage` only. Lane 3 is skipped (AC7). Deliberately names no
override.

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
import model_tier_gate  # noqa: E402
import session_model  # noqa: E402
from shell_parse import command_segments, strict_segments, strip_invocation_prefix  # noqa: E402

_MAX_TIER_READS = 6
_READ_TIMEOUT_SECONDS = 3
_POSTER_SCRIPTS = frozenset({"l1_post.py", "l2_post.py", "post_comment.py",
                             "post_lane_discussion.py"})
# harmonic-forge#843 AC1: no poster defaults to hrse. `l1_post.resolve_repo()`
# resolves the INVOKING checkout, so a harmonic-forge post was being scored
# against an hrse issue of the same number.
_MISE_POSTERS = frozenset({"l1-post", "l2-post", "lane-comment", "post-comment"})

# harmonic-forge#843 reforge, NC1: a receipt is the URL on a poster's OWN line.
_RECEIPT_URL_RE = re.compile(
    r"github\.com/([\w.-]+/[\w.-]+)/issues/(\d{1,10})#issuecomment-\d+")
_POSTER_IN_COMMAND_RE = re.compile(
    r"l1-post|l1_post|l2-post|l2_post|post-comment|post_comment|lane-comment"
    r"|post_lane_discussion|gh\s+issue\s+comment|--method\s+POST|-X\s+POST"
    # `gh api …/comments -f body=…` is an implicit POST (preclose).
    r"|gh\s+api\s+\S*issues/\d+/comments\b.*(?:\s-[fF]\s|--(?:raw-)?field[\s=]|--input\b)")
_RECEIPT_LINE_RE = re.compile(
    r"^\s*(?:\[l1-post\] (?:posted and refetched|AE posted|sweep posted) "
    r"|\[POST-COMMENT\] Posted: |\[post-comment\] posted and refetched )")
_API_COMMENTS_RE = re.compile(r"(?:^|/)repos/([^/\s]+/[^/\s]+)/issues/(\d{1,10})/comments/?$")
_ISSUE_URL_RE = re.compile(r"github\.com/([\w.-]+/[\w.-]+)/issues/(\d{1,10})(?!\d)")
_GH_FIELD_FLAGS = frozenset({"-f", "-F", "--field", "--raw-field", "--input"})
# The transcript tail read's bound, passed to `session_model._tail_lines`.
_SCAN_MAX_BYTES = 4 << 20
_SCAN_CHUNK_BYTES = 65536
_TRUNCATED_NOTE = "backstop scan truncated; earlier posts in this turn were not checked"


def _flag(tokens: list[str], *names: str) -> str | None:
    for index, token in enumerate(tokens):
        for name in names:
            if token == name and index + 1 < len(tokens):
                return tokens[index + 1]
            if name.startswith("--") and token.startswith(name + "="):
                return token.split("=", 1)[1]
    return None


def _as_int(value: str | None) -> int | None:
    if value is None:
        return None
    match = _ISSUE_URL_RE.search(value)
    if match:
        return int(match.group(2))
    # harmonic-forge#1647 survivor 4: int() of 4,301+ digits raises ValueError.
    return int(value) if value.isdigit() and len(value) <= 10 else None


def posted_targets(command: str, cwd_repo) -> list[tuple[str, int]]:
    """`(repo, issue)` pairs a Bash command posts a comment to.

    `cwd_repo` is a zero-argument callable, so the cwd's `git`/`mise.toml`
    read happens only for a post that actually needs it.
    """
    try:
        segments = command_segments(command)
    except ValueError:
        return []
    targets: list[tuple[str, int]] = []
    for raw in segments:
        tokens = strip_invocation_prefix(raw)
        if not tokens:
            continue
        names = [os.path.basename(t) for t in tokens]
        repo: str | None = None
        issue: int | None = None
        script = next((i for i, n in enumerate(names) if n in _POSTER_SCRIPTS), None)
        if script is not None:
            rest = tokens[script + 1:]
            if names[script] == "l2_post.py" and "post" not in rest:
                continue  # snapshot / resolve-lock post nothing
            issue = _as_int(_flag(rest, "--issue"))
            repo = _flag(rest, "--repo")
        elif names[0] == "mise" and any(t in _MISE_POSTERS for t in tokens):
            task = next(t for t in tokens if t in _MISE_POSTERS)
            rest = tokens[tokens.index(task) + 1:]
            issue = _as_int(_flag(rest, "--issue"))
            repo = _flag(rest, "--repo")
        elif names[0] == "gh" and tokens[1:3] == ["issue", "comment"] and len(tokens) > 3:
            issue = _as_int(tokens[3])
            url = _ISSUE_URL_RE.search(tokens[3])
            repo = _flag(tokens[4:], "--repo", "-R") or (url.group(1) if url else None)
        elif names[0] == "gh" and len(tokens) > 1 and tokens[1] == "api":
            path = next((t for t in tokens[2:] if _API_COMMENTS_RE.search(t)), None)
            if path is None:
                continue
            method = (_flag(tokens, "-X", "--method") or "").upper()
            has_fields = any(t in _GH_FIELD_FLAGS or t.startswith("--field=")
                             or t.startswith("--raw-field=") for t in tokens)
            if method != "POST" and not (has_fields and not method):
                continue
            match = _API_COMMENTS_RE.search(path)
            repo = match.group(1)
            issue = int(match.group(2))
            if "{owner}" in repo or "{repo}" in repo:
                repo = None
        else:
            continue
        if issue is None:
            continue
        repo = repo or cwd_repo()
        if repo and (repo, issue) not in targets:
            targets.append((repo, issue))
    return targets


def _is_prompt_block(block) -> bool:
    """A well-formed prompt block (harmonic-forge#1719 survivors 6 and 12,
    operator D96): a dict with a non-empty string `type` other than
    `tool_result`, where a `text` block carries a string `text` and an
    `image` block a dict `source`. An unknown but well-formed type counts, so
    a new prompt block type ends the turn: reading past a real prompt would
    let scan_turn's other reader (require_probed_operator_commands) fail
    toward silence."""
    if not isinstance(block, dict):
        return False
    kind = block.get("type")
    if not isinstance(kind, str) or not kind or kind == "tool_result":
        return False
    if kind == "text":
        return isinstance(block.get("text"), str)
    if kind == "image":
        return isinstance(block.get("source"), dict)
    return True  # D96


def _is_turn_start(entry: dict) -> bool:
    if entry.get("type") != "user" or entry.get("isMeta") or entry.get("isSidechain"):
        return False
    content = (entry.get("message") or {}).get("content")
    if isinstance(content, str):
        return True
    if isinstance(content, list):
        # harmonic-forge#1719 D80-2, D94: only a non-empty list of prompt
        # blocks is a turn start. Anything else is a malformed record; the scan
        # reads past it (toward a report) instead of stopping.
        return bool(content) and all(_is_prompt_block(b) for b in content)
    return False


def turn_posts(transcript_path: str) -> list[tuple[str, str | None, str]]:
    """`(command, model_of_that_call, tool_use_id)` for this turn's successful
    Bash calls, oldest first."""
    return scan_turn(transcript_path)[0]


def _bytes_scanned(size: int) -> int:
    """How much of a `size`-byte file `_tail_lines` reads: whole chunks until
    `_SCAN_MAX_BYTES` is reached, never more than the file."""
    chunks = -(-_SCAN_MAX_BYTES // _SCAN_CHUNK_BYTES)
    return min(size, chunks * _SCAN_CHUNK_BYTES)


def _result_text(block: dict) -> str:
    content = block.get("content")
    if isinstance(content, str):
        return content
    if isinstance(content, list):
        return "\n".join(part.get("text", "") for part in content
                         if isinstance(part, dict) and isinstance(part.get("text"), str))
    return ""


_SYNTHETIC_MODEL = "<synthetic>"
_SCRIPT_ID_PREFIX = "repl_"


def _is_script_pair(call_entry: dict | None, result_entry: dict | None, tool_use_id: str) -> bool:
    """A Code Mode script-call pair (harmonic-forge#1642): the one test both the
    receipt fallback and model borrowing use, so the two cannot disagree on
    which records are a script call's. Each condition is its own check."""
    if not isinstance(call_entry, dict) or not isinstance(result_entry, dict):
        return False
    if call_entry.get("isVirtual") is not True:  # (a)
        return False
    if (call_entry.get("message") or {}).get("model") != _SYNTHETIC_MODEL:  # (b)
        return False
    if not str(tool_use_id or "").startswith(_SCRIPT_ID_PREFIX):  # (c)
        return False
    if result_entry.get("isVirtual") is not True:  # (d)
        return False
    content = (result_entry.get("message") or {}).get("content")
    return isinstance(content, list) and any(  # (e)
        isinstance(block, dict) and block.get("type") == "tool_result"
        and block.get("tool_use_id") == tool_use_id for block in content)


def _record_result_text(entry: dict, block: dict, call: dict | None) -> str:
    """`_result_text(block)`, except for a Code Mode script call's result
    (harmonic-forge#1642): its block `content` is empty and its output sits in
    the record's `toolUseResult`, read only when `call` and this record are a
    script pair (`_is_script_pair`)."""
    text = _result_text(block)
    tool_use_result = entry.get("toolUseResult")
    if text != "":
        return text
    if not isinstance(tool_use_result, dict):
        return text
    if not _is_script_pair(call, entry, str(block.get("tool_use_id") or "")):
        return text
    return "\n".join(value for value in (tool_use_result.get("stdout"),
                                          tool_use_result.get("stderr"))
                     if isinstance(value, str))


def _anchor_model(anchor: dict, by_uuid: dict[str, dict]) -> str | None:
    """The REPL model an anchor names (harmonic-forge#1642): `anchor` must be a
    non-sidechain user record carrying `sourceToolAssistantUUID` and a
    tool_result, and that source a non-sidechain assistant record with a
    non-empty, non-synthetic model and a `REPL` tool_use whose id the
    tool_result answers. Anything else is None."""
    if anchor.get("type") != "user":
        return None
    if anchor.get("isSidechain"):
        return None
    source_uuid = anchor.get("sourceToolAssistantUUID")
    if not isinstance(source_uuid, str):
        return None
    content = (anchor.get("message") or {}).get("content")
    if not isinstance(content, list):
        return None
    # The id match below needs a tool_result: an anchor with none names nothing.
    result_ids = {block.get("tool_use_id") for block in content
                  if isinstance(block, dict) and block.get("type") == "tool_result"}
    source = by_uuid.get(source_uuid)
    if not isinstance(source, dict):
        return None
    if source.get("type") != "assistant":
        return None
    if source.get("isSidechain"):
        return None
    message = source.get("message") or {}
    model = message.get("model")
    if not isinstance(model, str) or not model:
        return None
    if model == _SYNTHETIC_MODEL:
        return None
    source_content = message.get("content")
    if not isinstance(source_content, list):
        return None
    for block in source_content:
        if not isinstance(block, dict) or block.get("type") != "tool_use":
            continue
        if block.get("name") != "REPL":
            continue
        if block.get("id") not in result_ids:
            continue
        return model
    return None


def _repl_model(start_uuid: str, by_uuid: dict[str, dict]) -> str | None:
    """The model of the REPL call that ran the script call recorded at
    `start_uuid` (harmonic-forge#1642). The walk follows `parentUuid` through
    virtual records only; the first non-virtual parent is the anchor, which
    must be the REPL's tool_result (`_anchor_model`). Nothing walks past the
    anchor: a broken chain, a repeated uuid, or a failed anchor is None."""
    seen = {start_uuid}
    current = by_uuid.get(start_uuid)
    for _ in range(len(by_uuid)):
        if not isinstance(current, dict):
            return None
        parent = current.get("parentUuid")
        if not isinstance(parent, str) or parent in seen:
            return None
        seen.add(parent)
        current = by_uuid.get(parent)
        if not isinstance(current, dict):
            return None
        if current.get("isVirtual") is not True:
            return _anchor_model(current, by_uuid)
    return None


# Leading zeros are outside the 10-digit cap in both regexes below
# (harmonic-forge#1647 D71, harmonic-forge#1719): the cap bounds the integer,
# so `00000000999` is issue 999, and an 11-digit number with no leading zero is
# still out of range. `gh issue comment` also takes one optional quote before
# the number, so `'999'` and `"00000000999"` read as issue 999 (#1719 AC1).
_GH_COMMENT_SEGMENT_RE = re.compile(
    r"gh\s+issue\s+comment\s+['\"]?(?:\S*/issues/)?0*(\d{1,10})\b")
# A `gh api` POST flag (harmonic-forge#1719 survivor 9): `--method POST`,
# `--method=POST`, `-X POST`, `-XPOST`, `-X=POST`, any of them quoted and in any
# case, or a field flag, `-f x`/`-fx` included. Matched anywhere in the segment,
# before or after the path. No method is read as a non-POST: an explicit-method
# read with fields is an accepted false report (operator D94, like D81's).
_GH_API_POST_FLAG = (r"(?:--method[=\s]+['\"]?(?i:POST)|-X\s*=?['\"]?(?i:POST)"
                     r"|\s-[fF]\s|\s-[fF]\S|--(?:raw-)?field[\s=]|--input\b)")
_GH_API_POST_SEGMENT_RE = re.compile(
    # the path may follow other flags (`-H …`, `--hostname …`; pass-2 #4, #5)
    r"gh\s+api(?=\s)[^&;|\n]*?\s\S*issues/0*(\d{1,10})/comments\b[^&;|\n]*?"
    + _GH_API_POST_FLAG
    # the POST flag may also come before the path (reforge pass-2 #4)
    + r"|gh\s+api(?=\s)[^&;|\n]*?" + _GH_API_POST_FLAG
    + r"[^&;|\n]*?\s\S*issues/0*(\d{1,10})/comments\b")
# A command that RUNS TESTS prints fixture receipts, never real ones (pass-2 #3).
# harmonic-forge#1719: it suppresses only the named-poster paths (receipt line,
# `l2_post` JSON). A bare `gh` post's receipt is already bound to the issue its
# posting segment names, so a chained test run never hides it.
_TEST_RUN_RE = re.compile(r"\b(?:unittest|pytest|run_tests\.py|vitest)\b|mise\s+run\s+(?:test|check)\b")
_PYTHON_RE = re.compile(r"python3?(?:\.\d+)?")


def _runs_named_poster(command: str) -> bool:
    """harmonic-forge#1690 (operator Q9, comment 7720273909): True when some
    segment's command word, after the shared invocation-prefix strip, is a named
    poster: the script itself, `python[3] <script>`, or `mise run <poster task>`.
    `_TEST_RUN_RE` then no longer hides that call's receipt lines, so a test word
    in a quoted body, a comment or a chained test run cannot drop a real post.
    A poster named only as an argument (`git diff tools/gh/l1_post.py`) is not one.
    Stated residual: a call that runs both tests and a named poster also reads the
    tests' fixture receipt lines; the output is not split by segment (F1941)."""
    try:
        segments = strict_segments(command)
    except ValueError:
        return False
    for raw in segments:
        # A backslash-newline continuation leaves the newline on the next word
        # (posix shlex); bash drops it, so the command word is read without it.
        tokens = [t.lstrip() for t in strip_invocation_prefix(raw)]
        names = [os.path.basename(t) for t in tokens]
        if names and _PYTHON_RE.fullmatch(names[0]):
            tokens, names = tokens[1:], names[1:]
        if not names:
            continue
        if names[0] in _POSTER_SCRIPTS:
            # l2_post has no option before its subcommand, so `post` is the
            # first argument; `--help post` posts nothing (preclose XF-2).
            if names[0] == "l2_post.py" and tokens[1:2] != ["post"]:
                continue  # snapshot / resolve-lock post nothing (posted_targets)
            return True
        # Q9's `mise run <poster task>`: a poster task anywhere after a `run`
        # (or `r`) word, so mise and `run` options (`-C`, `-f`) and a `:::` task
        # list cannot shift it out of view, while a subcommand that runs nothing
        # (`mise tasks info l1-post`) is not a post (preclose P2-5).
        if names[0] == "mise":
            run_at = next((i for i, t in enumerate(tokens) if t in ("run", "r")), None)
            if run_at is not None and any(t in _MISE_POSTERS for t in tokens[run_at + 1:]):
                return True
    return False


def _bare_gh_post_numbers(command: str) -> set[int]:
    """Issue numbers a bare `gh` POST in this command targets. A bare `gh` post
    prints only the URL (or JSON with it), so its receipt is bound to the
    issue the posting SEGMENT names: a chained read of another issue never
    counts, and a chained post still does (harmonic-forge#843 preclose)."""
    numbers = {int(n) for n in _GH_COMMENT_SEGMENT_RE.findall(command)}
    for groups in _GH_API_POST_SEGMENT_RE.findall(command):
        numbers |= {int(n) for n in groups if n}
    return numbers


def _receipt_urls(command: str, text: str, errored: bool = False) -> list[tuple[str, int]]:
    """`(repo, issue)` this one Bash result proves it posted to (NC1).

    A named poster's receipt is the URL on its own receipt line (or, for
    `l2_post`, the `url` of its one JSON result). A bare `gh` post's receipt is
    a printed comment URL whose issue number the posting segment names.

    `errored` is accepted and ignored (harmonic-forge#1647, operator D69): an
    errored call's bare receipt counts exactly as an exit-0 call's does. A read
    in the same command that prints that issue's comment URL can therefore be
    reported as a post; the backstop fails toward a report, never a miss.
    Deciding from shell text which segments ran (`exit`, `&&`, subshells, `cd`)
    leaked in every round, so it is not attempted.

    A command that runs tests (`_TEST_RUN_RE`) reads no named-poster receipt
    line or `l2_post` JSON, which carry fixture receipts; its bare `gh` post
    receipts still count (harmonic-forge#1719). A command that also runs a named
    poster in command position (`_runs_named_poster`) reads them anyway
    (harmonic-forge#1690)."""
    bare_numbers = _bare_gh_post_numbers(command)
    # harmonic-forge#1719 survivor 9: a bare `gh api` post the segment regex
    # reads (`--method=POST`, `-fbody=x`) passes the poster gate too.
    if not bare_numbers and not _POSTER_IN_COMMAND_RE.search(command):
        return []
    # harmonic-forge#1690: a named poster in command position keeps its receipt.
    test_run = bool(_TEST_RUN_RE.search(command)) and not _runs_named_poster(command)
    found: list[tuple[str, int]] = []
    l2_post = "l2_post" in command or "l2-post" in command

    def add(repo: str, number: str) -> None:
        pair = (repo.lower(), int(number))
        if pair not in found:
            found.append(pair)

    for line in text.splitlines():
        if not test_run and _RECEIPT_LINE_RE.match(line):
            for repo, number in _RECEIPT_URL_RE.findall(line):
                add(repo, number)
            continue
        if not test_run and l2_post and line.lstrip().startswith("{"):
            # `l2_post.py` prints ONE JSON result whose `url` is the created
            # comment; a chained `gh api .../comments` read prints `html_url`.
            try:
                data = json.loads(line)
            except (ValueError, RecursionError):
                # ValueError covers JSONDecodeError and int()'s 4,300-digit
                # limit; one bad line never drops this call's other lines
                # (post-verdict survivors 3 and 4).
                data = None
            if isinstance(data, dict) and isinstance(data.get("url"), str):
                for repo, number in _RECEIPT_URL_RE.findall(data["url"]):
                    add(repo, number)
            # harmonic-forge#1719 pass-2 survivor 6 (D99): no `continue`. The
            # same line also takes the bare-number read below, so a bare `gh`
            # post whose text merely contains `l2_post` keeps its `html_url`.
        for repo, number in _RECEIPT_URL_RE.findall(line):
            if int(number) in bare_numbers:
                add(repo, number)
    return found


def scan_turn(transcript_path: str, with_receipts: bool = False, drop_background: bool = False,
              require_result: bool = False, with_output: bool = False):
    """`(turn_posts, truncated)`. `truncated` is True when the bounded tail
    read ran out before reaching the turn's first entry (harmonic-forge#656
    preclose fix 6), so earlier calls in this turn were never seen.

    `with_receipts=True` (harmonic-forge#843 reforge) also returns this turn's
    post receipts, `(repo, issue, model)`, from the SAME bounded pass:
    `(turn_posts, truncated, receipts)`. The default shape is unchanged. There
    is one receipt per post, oldest first: two posts to one issue are two
    receipts, each with its own call's model (harmonic-forge#1647). Receipts
    are read from errored calls too (`gh issue comment N …; exit 1` posts and
    then errors); `turn_posts` still drops them (harmonic-forge#1647 A2).

    `drop_background=True` (harmonic-forge#1151) also drops a Bash call run
    with `run_in_background`: its tool_result acknowledges the launch, so a
    non-error result says nothing about the command's exit. `require_result=True`
    also drops a call with no tool_result yet: no result is no evidence.

    `with_output=True` (harmonic-forge#1974) returns each kept call as
    `(command, output_text)` instead of `(command, model, tool_use_id)`, the
    text read as `with_receipts` reads it (`_record_result_text`, Code Mode
    included). The default shape is unchanged for every other caller.

    Code Mode (harmonic-forge#1642): a script call is a virtual assistant
    record with model `"<synthetic>"` and a `repl_` tool_use id, answered by a
    virtual user record whose tool_result `content` is empty and whose output
    is the record's `toolUseResult`. That output is read only for such a pair
    (`_record_result_text`). The call takes the model of the REPL call its
    `parentUuid`/`sourceToolAssistantUUID` links name (`_repl_model`), resolved
    after the walk from the records this same bounded pass saw; when the links
    do not resolve, the call keeps `"<synthetic>"`, which is never high-tier,
    so the report fires. Every other record is read as before.

    The limit: in the capture (CLI 2.1.332) every `parentUuid` is the chain
    leaf, so link order equals write order. Attribution is sound for a script
    whose records are flushed when its REPL call completes. A script written
    after a later REPL's result takes that later REPL's model, so after a
    switch to a high model its post goes unreported; that residual is
    harmonic-forge#1644's to measure, and the transcript cannot close it."""
    errored: set[str] = set()
    answered: set[str] = set()
    calls: list[tuple[str, str | None, str]] = []
    results: dict[str, str] = {}
    script_results: dict[str, list[tuple[dict, dict]]] = {}
    result_records: dict[str, dict] = {}
    call_records: dict[str, dict] = {}
    by_uuid: dict[str, dict] = {}
    pending: list[tuple[int, dict]] = []
    reached_turn_start = False
    try:
        size = os.path.getsize(transcript_path)
        for line in session_model._tail_lines(transcript_path, chunk_size=_SCAN_CHUNK_BYTES,
                                              max_bytes=_SCAN_MAX_BYTES):
            try:
                entry = json.loads(line)
            except (ValueError, RecursionError):
                # a 4,301-digit integer or deep nesting in one record never
                # aborts the scan (post-verdict survivors 3 and 4)
                continue
            if not isinstance(entry, dict):
                continue
            # harmonic-forge#1647 D71: per-record isolation. A record of an
            # unexpected shape (a list message or uuid, an unhashable id) that
            # raises anywhere in its own processing, turn-start detection
            # included, is skipped; it never aborts the scan of the others.
            try:
                if _is_turn_start(entry):
                    reached_turn_start = True
                    break
                if isinstance(entry.get("uuid"), str):
                    by_uuid.setdefault(entry["uuid"], entry)
                message = entry.get("message")
                if not isinstance(message, dict):
                    continue
                content = message.get("content")
                if not isinstance(content, list) or entry.get("isSidechain"):
                    continue
                if entry.get("type") == "user":
                    for block in content:
                        # harmonic-forge#1719 survivor 7: only a non-empty string
                        # id is recorded, so nothing is ever answered, errored or
                        # read under "" and a falsy-id call pairs with nothing.
                        if isinstance(block, dict) and block.get("type") == "tool_result" \
                                and isinstance(block.get("tool_use_id"), str) \
                                and block.get("tool_use_id"):
                            tool_use_id = block.get("tool_use_id")
                            answered.add(tool_use_id)
                            # harmonic-forge#1642: the newest record per id, the
                            # same rule as call_records, on every pass.
                            result_records.setdefault(tool_use_id, entry)
                            if block.get("is_error"):
                                errored.add(tool_use_id)
                            if with_receipts or with_output:
                                # harmonic-forge#1647 A2: an errored call's output
                                # is read too; `cmd; exit 1` posts and errors.
                                # harmonic-forge#1719 survivor 5: every duplicate
                                # result's text is read, oldest first, so a
                                # malformed duplicate never hides another's receipt.
                                text = _result_text(block)
                                if tool_use_id in results:
                                    text = text + "\n" + results[tool_use_id]
                                results[tool_use_id] = text
                                # met before its call in this backward walk;
                                # admitted after the walk. Every duplicate is
                                # kept, newest first (#1719 survivors 5, 11).
                                script_results.setdefault(tool_use_id, []).append((entry, block))
                elif entry.get("type") == "assistant":
                    model = message.get("model")
                    for block in content:
                        if isinstance(block, dict) and block.get("type") == "tool_use" \
                                and block.get("name") == "Bash" \
                                and isinstance(block.get("input"), dict) \
                                and isinstance(block.get("id") or "", str):
                            command = block["input"].get("command")
                            if drop_background and block["input"].get("run_in_background"):
                                continue
                            if isinstance(command, str):
                                # A falsy id is kept as "" so turn_posts lists the
                                # call as before; no result, error or answer is
                                # ever recorded under "" (harmonic-forge#1719), so
                                # it pairs with nothing.
                                tool_use_id = block.get("id") or ""
                                call_records.setdefault(tool_use_id, entry)
                                pending.append((len(calls), entry))
                                calls.append((command, model, tool_use_id))
            except Exception:  # noqa: BLE001 -- skip only this record
                continue
    except OSError:
        return ([], False, []) if with_receipts else ([], False)
    truncated = not reached_turn_start and size > _bytes_scanned(size)
    # harmonic-forge#1647 D71: the same per-record isolation for Code Mode
    # attribution. A record that raises keeps what the walk gave it: its call
    # keeps "<synthetic>" (never high-tier, so the report fires) and its result
    # keeps its block text; every other record is attributed as before.
    for index, call_entry in pending:
        try:
            tool_use_id = calls[index][2]
            if not _is_script_pair(call_entry, result_records.get(tool_use_id), tool_use_id):
                continue
            repl_model = _repl_model(call_entry.get("uuid"), by_uuid)
            if repl_model is not None:
                command, _model, tool_use_id = calls[index]
                calls[index] = (command, repl_model, tool_use_id)
        except Exception:  # noqa: BLE001 -- skip only this record
            continue
    for tool_use_id, records in script_results.items():
        # Script pairs only: every other id reads all its duplicate results'
        # texts as the walk joined them, the oldest included (two-pass PATCH
        # P1, harmonic-forge#1719 survivor 5). A script pair reads every
        # duplicate's `_record_result_text` too, joined oldest first the same
        # way (harmonic-forge#1719 survivors 5 and 11).
        try:
            # harmonic-forge#1719 pass-2 survivors 1-3 (D99): any duplicate
            # that pairs admits the id, not only the newest, so a newer
            # non-virtual duplicate never hides an older virtual record's
            # stdout. `_record_result_text` still checks each record.
            call = call_records.get(tool_use_id)
            if not any(_is_script_pair(call, entry, tool_use_id) for entry, _ in records):
                continue
            results[tool_use_id] = "\n".join(
                _record_result_text(entry, block, call) for entry, block in reversed(records))
        except Exception:  # noqa: BLE001 -- skip only this record
            continue
    calls.reverse()
    kept = [call for call in calls if call[2] not in errored
            and (not require_result or call[2] in answered)]
    if with_output:
        kept = [(call[0], results.get(call[2], "")) for call in kept]
    if not with_receipts:
        return kept, truncated
    # harmonic-forge#1647 A2: receipts come from errored calls too. An exit
    # status is not proof that nothing posted; the receipt URL is.
    receipts: list[tuple[str, int, str | None]] = []
    for command, model, tool_id in calls:
        if require_result and tool_id not in answered:
            continue
        try:
            urls = _receipt_urls(command, results.get(tool_id, ""), errored=tool_id in errored)
        except (ValueError, RecursionError):
            # one unparseable call never drops the others (pass-2 survivor 4;
            # RecursionError: post-verdict survivor 4)
            continue
        for repo, issue in urls:
            receipts.append((repo, issue, model))
    return kept, truncated, receipts


def _timed_run(cmd: list[str]) -> subprocess.CompletedProcess:
    return model_tier_gate.timed_run(cmd, timeout=_READ_TIMEOUT_SECONDS)


def run(payload: dict, env: dict | None = None, lookup=None, fallback_model=None) -> dict | None:
    env = os.environ if env is None else env
    if env.get("LANE") == "3":
        return None
    transcript_path = payload.get("transcript_path") or ""
    cwd = payload.get("cwd") or os.getcwd()

    # harmonic-forge#843 reforge: receipts only (operator ruling 4).
    _calls, truncated, posted = scan_turn(transcript_path, with_receipts=True)
    messages: list[str] = [_TRUNCATED_NOTE + "."] if truncated else []
    if not posted:
        return _report(messages)

    if lookup is None:
        from tier_model_trigger_check import NO_BOARD, _boards, lookup_tier  # noqa: PLC0415

        boards = _boards()

        def lookup(repo, number):
            # harmonic-forge#820: `lookup_tier` reads each repo's board as that repo's own slot
            # and board owner (ttl=0, preclose fix 7: a Tier raised mid-turn must not be hidden by
            # the edit gate's cache), so a kenekted issue is not read as vitalharmony.
            tier, error = lookup_tier(repo, number, boards)
            return (None, None) if tier is NO_BOARD else (tier, error)

    # harmonic-forge#1647: every post's model is checked, grouped by issue in
    # first-post order. An issue is skipped only when every one of its models is
    # high; the cap counts Tier reads made, so an all-high issue costs none.
    by_issue: dict[tuple[str, int], list[str | None]] = {}
    for repo, issue, call_model in posted:
        by_issue.setdefault((repo, issue), []).append(call_model)
    session_models: list[str | None] = []

    def resolve(call_model):
        if call_model or fallback_model:
            return call_model or fallback_model
        if not session_models:  # resolved at most once per run
            session_models.append(session_model.current_model(
                transcript_path, cwd, payload.get("session_id")))
        return session_models[0]

    reads = 0
    unchecked: list[str] = []
    for (repo, issue), call_models in by_issue.items():
        low = []
        for call_model in call_models:
            # harmonic-forge#1647 D71: per-record isolation. A post whose model
            # has an unexpected shape (a list, a number) is skipped; it never
            # suppresses the report for the other posts. harmonic-forge#1719
            # D80-4: for a valid model, a classifier failure counts the post as
            # not high-tier, so the report fires.
            model = resolve(call_model)
            if model is not None and not isinstance(model, str):
                continue
            try:
                high = model_tier_gate.claude_model_is_high(model)
            except Exception:  # noqa: BLE001 -- a failure reports, never hides
                high = False
            if not high:
                low.append(model)
        if not low:
            continue  # no board read needed: a high model satisfies any Tier
        label = low[0] or "an unresolved model"
        if reads >= _MAX_TIER_READS:
            # harmonic-forge#1647 A1: past the cap, name it; never go silent.
            unchecked.append(f"{repo}#{issue} ({label})")
            continue
        reads += 1
        tier, error = lookup(repo, issue)
        if tier is model_tier_gate.LOOKUP_FAILED:
            messages.append(
                f"Posted on {repo}#{issue} from {label}, but its Tier could not be read "
                f"({(error or 'unknown error')[:200]}); check whether it is deep."
            )
        elif tier in model_tier_gate.ESCALATING_TIERS:
            messages.append(
                f"Posted on {repo}#{issue} (Tier {tier}) from {label}; this needs "
                f"redoing on a high-tier model."
            )
    if unchecked:
        messages.append(
            f"Tier not checked for posts from a model that is not high-tier (read cap of "
            f"{_MAX_TIER_READS} reached): {', '.join(unchecked)}; check whether any is deep."
        )
    return _report(messages)


def _report(messages: list[str]) -> dict | None:
    if not messages:
        return None
    return {"systemMessage": "\n".join(messages) + " (harmonic-forge#656)"}


def main() -> None:
    try:
        payload = json.load(sys.stdin)
        if not isinstance(payload, dict):
            return
        result = run(payload)
    except Exception as exc:  # noqa: BLE001 -- a report must never break a turn
        print(f"tier_model_stop_backstop: internal error: {exc!r}", file=sys.stderr)
        return
    if result:
        print(json.dumps(result))


if __name__ == "__main__":
    main()
