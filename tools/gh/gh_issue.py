#!/usr/bin/env python3
"""Create a GitHub issue and, if a project board is configured, add it there.

Generalized from HRSE2's original `scripts/gh_issue.py` (harmonic-forge#53),
which hardcoded `GH_REPO`/`PROJECT_OWNER`/`PROJECT_NUMBER` for
vitalharmony/hrse. `--repo` is now required with no default (same fix as
`post_comment.py`, same incident class as #50). Board owner/number are
optional — supplied via `--project-owner`/`--project-number` or the
the repo->board map (harmonic-forge#107); the env vars a project's own `mise.toml`
sets — and board-add is skipped entirely (not treated as an error) when
neither is configured, since not every project has a project board.

GraphQL-quota efficiency (harmonic-forge#203): issue creation goes through
`gh api -X POST` (pure REST) rather than `gh issue create`, which was found
live to route through GraphQL for a REST-capable operation. Board field
writes (`Status`, `Tier`) share one `project view` + `field-list` fetch
per `add_to_board()` call instead of each independently re-fetching —
GitHub's GraphQL limiting is cost-based (query complexity/node count, not
per-request), so halving the fetch count is a real, not cosmetic, saving.
"""

import json
import argparse
import functools
import os
import re
import shlex
import subprocess
import sys
from types import SimpleNamespace
from collections.abc import Callable, Iterable
from dataclasses import dataclass, field
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

sys.path.insert(0, str(Path(__file__).resolve().parent))

from retired_artifacts import RETIRED_ARTIFACTS, RETIRED_COMMAND_FRAGMENTS
import board_rest  # (harmonic-forge#2055)
import deferral_store  # (harmonic-forge#1564)
import gh_copy  # (harmonic-forge#2167: never raises)

sys.path.insert(0, str(Path(__file__).resolve().parent.parent / "hooks"))

import handoff_owed
sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "onboard"))
from manifest_identity import apply_project_identity
import _caller_path
import _preflight  # (harmonic-forge#1751: the --handoff-file receipt)

_BACKTICK_SPAN = re.compile(r"`([^`\n]+)`")


_PATH_KEY_SUFFIXES = (".py", ".md", ".toml", ".json")


def _is_path_key(key: str) -> bool:
    return "/" in key or key.endswith(_PATH_KEY_SUFFIXES)


#: harmonic-forge#1113 reforge pass 1. A path key's left boundary is the span
#: start, whitespace, a quote, "(", "=", or a "/" ending a directory prefix
#: (`~/harmonic-forge/GEMINI.md`); its right boundary is the span end,
#: whitespace, a quote, ")", ",", ";", ":" or "/" (a directory descendant).
#: "." and "-" are never boundaries, so `GEMINI.md.template` and
#: `tools/gemini-other/` are not flagged.
_PATH_LEFT = r"(?:(?<=[\s\"'(=/])|^)"
_PATH_RIGHT = r"(?=$|[\s\"'),;:/])"


def _path_key_pattern(key: str) -> re.Pattern[str]:
    # A directory key ("tools/gemini/") matches with or without its slash.
    return re.compile(_PATH_LEFT + re.escape(key.rstrip("/")) + _PATH_RIGHT)


def find_retired_citations(body: str) -> list[tuple[str, str]]:
    """(name, replacement-note) for each backtick-quoted retired artifact.

    harmonic-forge#379. Scoped to backtick-quoted spans -- never a bare
    word. That scope is deliberate, not an afterthought: the
    backlog-premise audit this check is drawn from found bare-word matching
    responsible for its worst false positives (flagging "Estimate" in every
    issue that correctly states one per HRSE2's planning rules (R-0268–R-0274,
    `.claude/skills/lane1-gate/SKILL.md` § Estimation and decomposition),
    flagging "Devin" in the issue whose whole point was scrubbing Devin
    references). A normal issue's free-text "Estimate: N points" line is
    never backtick-quoted, so it is excluded by construction.

    Inside a span (harmonic-forge#1113, sticky-wicket reforge): the
    requirement is that the retired name *occurs* in the span, not that
    the span equals it.
    - Path-shaped keys (containing "/" or ending in .py/.md/.toml/.json)
      match anywhere in the span between a left and a right boundary
      (`_PATH_LEFT`/`_PATH_RIGHT`), so prefixed paths, descendants,
      `cat GEMINI.md` and quoted paths are flagged, and longer names
      sharing a prefix (`GEMINI.md.template`) are not.
    - Word keys (`Estimate`, `Priority`, `L2P`, ...) still need the whole
      span to equal the key -- the #379 false-positive guard.
    - `RETIRED_COMMAND_FRAGMENTS` are regexes searched in the span, so
      `=` versus space and shell punctuation do not matter.
    """
    seen: list[tuple[str, str]] = []

    def add(name: str, note: str) -> None:
        if (name, note) not in seen:
            seen.append((name, note))

    for span in _BACKTICK_SPAN.findall(body):
        for key, note in RETIRED_ARTIFACTS.items():
            if _is_path_key(key):
                if _path_key_pattern(key).search(span):
                    add(key, note)
            elif span == key:
                add(key, note)
        for pattern, note in RETIRED_COMMAND_FRAGMENTS.items():
            if pattern.search(span):
                add(pattern.pattern, note)
    return seen

STATUS_OPTION_NAME = "Todo"


def _run(cmd: list[str], check: bool = True,
         env: dict[str, str] | None = None) -> subprocess.CompletedProcess:
    if env is None:
        return subprocess.run(cmd, capture_output=True, text=True, check=check)
    return subprocess.run(cmd, capture_output=True, text=True, check=check, env=env)


def _run_board(cmd: list[str], check: bool = True,
               owner: str | None = None) -> subprocess.CompletedProcess:
    """A Projects-board call: in a lane it carries the projects slot's token
    (harmonic-forge#1396, projects_token.projects_env), chosen here by the
    caller's own code and never from the command's text."""
    from projects_token import projects_env
    # `owner` names the board when the command names another account
    # (the issue repo owner in _find_existing_item; harmonic-forge#1396 post-verdict).
    from projects_token import NoLaneToken
    try:
        env = projects_env(cmd, owner=owner)
    except NoLaneToken as exc:  # harmonic-forge#1466: never a keyring call
        print(f"[GH] {exc}", file=sys.stderr)
        result = subprocess.CompletedProcess(cmd, 1, "", str(exc))
        if check:
            raise subprocess.CalledProcessError(1, cmd, "", str(exc)) from exc
        return result
    return _run(cmd, check=check, env=env)


#: harmonic-forge#1032 (R-0397). Words too common in issue titles to identify
#: an artifact's owner. Kept short on purpose: the AND-joined query already
#: does most of the precision work.
PRIOR_OWNER_STOPWORDS = frozenset({
    "about", "after", "before", "from", "have", "into", "never", "only",
    "over", "prints", "that", "then", "there", "this", "when", "with",
    "without", "should", "must", "does", "each", "every", "make", "makes",
})
_PRIOR_OWNER_MAX_KEYWORDS = 5
_TITLE_TOKEN_RE = re.compile(r"[\w.\-]+")


def title_keywords(title: str, limit: int | None = _PRIOR_OWNER_MAX_KEYWORDS) -> list[str]:
    """Up to `limit` distinctive lowercase title tokens, in title order.

    harmonic-forge#1825: `limit=None` returns every keyword (the follow-up
    overlap filter); the default keeps R-0397's five-keyword query unchanged."""
    seen: list[str] = []
    for token in _TITLE_TOKEN_RE.findall(title.lower()):
        token = token.strip(".-_")
        if len(token) < 4 or token in PRIOR_OWNER_STOPWORDS or token in seen:
            continue
        seen.append(token)
        if limit is not None and len(seen) == limit:
            break
    return seen


_SEARCH_JQ = ('"incomplete\\t\\(.incomplete_results)", '
              '(.items[] | [.number, .state, .title] | @tsv)')


def _search_refusal(repo: str, why: str) -> SystemExit:
    return SystemExit(
        f"[GH] prior-owner search failed for {repo}: {why}\n"
        "[GH] refusing to file -- R-0397 needs that search (harmonic-forge#1032). "
        "GitHub's REST search limit is 30 requests/minute and resets within "
        "60 seconds; retry then, or pass "
        '--no-prior-owner "search unavailable: <why>".'
    )


def _search_titles(repo: str, query: str) -> list[tuple[int, str, str]]:
    """Exactly one REST call. Any result that cannot be trusted -- a non-zero
    exit, `incomplete_results` true, or output that does not parse -- fails
    closed, never reads as "no owner" (preclose passes 1-2, sticky-wicket)."""
    result = _run(
        ["gh", "api", "-X", "GET", "search/issues",
         "-f", f"q=repo:{repo} is:issue in:title {query}", "-f", "per_page=5",
         "--jq", _SEARCH_JQ],
        check=False,
        env={**os.environ, "GH_SHIM_CALLER": "gh_issue"},
    )
    if result.returncode != 0:
        raise _search_refusal(repo, result.stderr.strip())
    lines = result.stdout.splitlines()
    if not lines or lines[0] not in ("incomplete\tfalse", "incomplete\ttrue"):
        raise _search_refusal(repo, "unparseable search output")
    if lines[0] == "incomplete\ttrue":
        raise _search_refusal(repo, "GitHub returned incomplete_results (search timed out)")
    found: list[tuple[int, str, str]] = []
    for line in lines[1:]:
        parts = line.split("\t", 2)
        if len(parts) != 3 or not parts[0].isdigit():
            raise _search_refusal(repo, f"unparseable search row: {line!r}")
        found.append((int(parts[0]), parts[1], parts[2]))
    return found


def find_prior_owners(repo: str, title: str) -> list[tuple[int, str, str]] | None:
    """Open or closed issues whose titles share this title's keywords (R-0397).

    harmonic-forge#1032. One AND-joined query (GitHub search's default) --
    an OR query matched nearly every filing (pitch-inspection finding 2),
    and an OR retry would be a second call (AC3). A failed search fails
    LOUD, like fetch_milestones: a query error must not read as "no owner".
    Returns None when the title has no searchable keyword: no search ran,
    which main() treats like a candidate, never as "no owner".
    """
    keywords = title_keywords(title)
    if not keywords:
        return None
    return _search_titles(repo, " ".join(keywords))


#: harmonic-forge#1825. A follow-up title ends `(follow-up to <name>#N)` or
#: `(follow-up to <owner>/<name>#N)`; the guard reads only that shape.
_FOLLOWUP_SUFFIX = re.compile(
    r"\s*\(follow-up to (?:(?P<owner>[\w.-]+)/)?(?P<name>[\w.-]+)#(?P<number>\d+)\)\s*$",
    re.IGNORECASE)
#: Shared title keywords (suffix stripped from both) that make an open
#: cross-referencing issue a duplicate candidate rather than a sibling.
_FOLLOWUP_MIN_SHARED = 3


def _followup_refusal(repo: str, why: str) -> SystemExit:
    return SystemExit(
        f"[GH] follow-up read failed for {repo}: {why}\n"
        "[GH] refusing to file -- the follow-up duplicate check (harmonic-forge#1825) "
        "needs the parent's timeline; retry, or pass "
        '--no-prior-owner "follow-up read unavailable: <why>".'
    )


def _strip_followup(title: str) -> str:
    return _FOLLOWUP_SUFFIX.sub("", title)


def find_open_followups(repo: str, title: str) -> list[tuple[int, str]]:
    """Open same-repo issues cross-referencing this follow-up's parent whose
    titles share at least `_FOLLOWUP_MIN_SHARED` keywords with it.

    harmonic-forge#1825. R-0397's AND search misses a twin worded differently
    (#1817 against #1808); both referenced the parent, so one paginated read
    of the parent's timeline finds it. No suffix, or a parent in another
    repo: `[]` and no call. Never None; a read that fails or does not parse
    raises (fail closed), never reads as "no follow-ups". GH_SHIM_CALLER is
    deliberately unset, so the shim's scan check sees this read.

    The timeline is decoded as JSON, never projected to delimited text: a
    title is an opaque string, so no character in it can change the row set
    (pass-1 sticky-wicket PATCH). `--paginate --slurp` wraps the pages in one
    array, decoded strictly (NaN/Infinity refuse; pass-2 F5). Zero pages,
    invalid JSON, a page that is not a list, an event that is not an object
    or has no string `event`, or a cross-referenced event whose fields
    (`pull_request` included; pass-2 F4) break GitHub's schema all refuse.
    """
    match = _FOLLOWUP_SUFFIX.search(title)
    if match is None:
        return []
    owner, name = repo.lower().split("/", 1) if "/" in repo else ("", repo.lower())
    if match["name"].lower() != name or (match["owner"] and match["owner"].lower() != owner):
        return []
    parent = int(match["number"])
    result = _run(
        ["gh", "api", "--paginate", "--slurp",
         f"repos/{repo}/issues/{parent}/timeline?per_page=100"],
        check=False,
    )
    if result.returncode != 0:
        raise _followup_refusal(repo, (result.stderr or "").strip() or f"exit {result.returncode}")

    def _no_constant(name: str) -> Any:
        raise ValueError(f"non-JSON constant {name}")
    try:
        pages = json.loads(result.stdout or "", parse_constant=_no_constant)
    except ValueError as exc:
        raise _followup_refusal(repo, f"timeline is not JSON: {exc}") from None
    if not isinstance(pages, list):
        raise _followup_refusal(repo, f"timeline pages are not a list: {type(pages).__name__}")
    if not pages:
        raise _followup_refusal(repo, "empty timeline output")
    mine = set(title_keywords(_strip_followup(title), None))
    found: list[tuple[int, str]] = []
    for page in pages:
        if not isinstance(page, list):
            raise _followup_refusal(repo, f"timeline page is not a list: {type(page).__name__}")
        for event in page:
            if not isinstance(event, dict):
                raise _followup_refusal(repo, f"timeline event is not an object: {event!r}")
            if not isinstance(event.get("event"), str):
                raise _followup_refusal(
                    repo, f"timeline event name is not a string: {json.dumps(event)[:300]}")
            if event["event"] != "cross-referenced":
                continue
            source = event.get("source")
            issue = source.get("issue") if isinstance(source, dict) else None
            if not isinstance(issue, dict):
                issue = {}
            repository = issue.get("repository")
            full_name = repository.get("full_name") if isinstance(repository, dict) else None
            number, state, row_title = issue.get("number"), issue.get("state"), issue.get("title")
            if (not isinstance(number, int) or isinstance(number, bool)
                    or state not in ("open", "closed")
                    or not isinstance(full_name, str) or not full_name
                    or not isinstance(row_title, str)
                    or not (issue.get("pull_request") is None
                            or isinstance(issue.get("pull_request"), dict))):
                raise _followup_refusal(
                    repo, f"unexpected timeline event shape: {json.dumps(source)[:300]}")
            if (state != "open" or issue.get("pull_request") is not None
                    or full_name.lower() != repo.lower() or number == parent):
                continue
            shared = mine & set(title_keywords(_strip_followup(row_title), None))
            if len(shared) >= _FOLLOWUP_MIN_SHARED:
                found.append((number, row_title))
    return found


def fetch_milestones(repo: str) -> dict[str, int]:
    """{title: number} for every open milestone on `repo`, or {} if it uses none.

    harmonic-forge#283 NC1: a failed query fails LOUD (SystemExit), never
    silently as an empty dict. An auth/network error must not be
    indistinguishable from "this repo genuinely has no milestones" — that
    would quietly make --milestone optional exactly when the check matters.
    """
    result = _run(
        ["gh", "api", f"repos/{repo}/milestones", "-X", "GET", "-f", "state=open",
         "--jq", ".[] | [.title, .number] | @tsv"],
        check=False,
    )
    if result.returncode != 0:
        raise SystemExit(
            f"[GH] cannot read milestones for {repo}: {result.stderr.strip()}\n"
            "[GH] refusing to file — a milestone query failure must not be "
            "mistaken for a repo that has none (harmonic-forge#283)."
        )
    milestones: dict[str, int] = {}
    for line in result.stdout.splitlines():
        if "\t" not in line:
            continue
        title, number = line.rsplit("\t", 1)
        milestones[title.strip()] = int(number)
    return milestones


def release_lines(repo: str, titles) -> str:
    """The open releases of `repo`, lowest first, one `title: thesis` per line
    (harmonic-forge#2151). The thesis is the milestone's own description. If it
    cannot be read, the title stands alone: this only words a refusal."""
    from release_milestone import is_release_title, release_key
    result = _run(
        ["gh", "api", f"repos/{repo}/milestones", "-X", "GET", "-f", "state=open",
         "--jq", '.[] | [.title, .description // ""] | @tsv'],
        check=False,
    )
    # Only a newline ends a line: a description may hold U+2028, which `splitlines` also splits at.
    lines = result.stdout.split("\n") if result.returncode == 0 else []
    theses = dict(line.split("\t", 1) for line in lines if "\t" in line)
    return "\n".join(
        f"{title}: {theses[title]}" if theses.get(title) else title
        for title in sorted(filter(is_release_title, titles), key=release_key))


#: `tooling-exception` says Lane 1 may execute an issue alone. `tooling` is what
#: keeps Lane 2 from picking it up. They are two halves of one decision and were
#: applied by hand, so they drifted -- 11 issues carried the exception without
#: the label (harmonic-forge#616). Operator: "this is crucial for avoiding
#: overlap." Same shape as #590/#594/#605: a rule that exists and is not reached
#: at the point of use.
_IMPLIED_LABELS = {"tooling-exception": "tooling"}

#: harmonic-forge#778 AC1. Matches the two phrasings the issue body names as
#: examples ("Tooling Exception", "Tooling, so Lane 1 handles it") plus the
#: bare noun phrase on its own line, case-insensitive -- a body that
#: self-declares the exception without the arming label is exactly #769/
#: #772/#774's failure mode. Deliberately loose (word boundary, not an exact
#: phrase set): the goal is catching every real declaration, and a false
#: positive here costs one extra `--labels` word, not a silent gap.
_TOOLING_EXCEPTION_BODY_RE = re.compile(r"\btooling[\s,-]+exception\b", re.IGNORECASE)


def normalise_labels(labels: list[str]) -> list[str]:
    """Add every label another label implies, transitively.

    Additive only: this never removes or rewrites what the caller asked for,
    and a label already present is not duplicated.

    **Transitive, not one hop** (harmonic-forge#616 preclose finding). The first
    version iterated the caller's list, so a label added by an implication was
    never itself consulted -- with a chained table `{"a": "b", "b": "c"}`,
    `["a"]` yielded `["a", "b"]` and silently dropped `c`. That would have made
    AC4's promise false: the next editor adds a row, does the data-only change
    the table advertises, and gets a partially-applied result with nothing to
    surface it. A worklist fixes it, and the `seen` guard means a cyclic table
    terminates rather than hanging the filing tool.
    """
    out = list(labels)
    pending = list(labels)
    seen: set[str] = set()
    while pending:
        label = pending.pop(0)
        if label in seen:
            continue
        seen.add(label)
        implied = _IMPLIED_LABELS.get(label)
        if implied:
            if implied not in out:
                out.append(implied)
            pending.append(implied)
    return out


_ISSUE_NUMBER = re.compile(r"/issues/(\d+)\s*$")


def _issue_number(issue_url: str) -> int | None:
    """The issue number from the URL `create_issue()` returns, or `None`.

    `create_issue()` already asks REST for `.html_url` and nothing else, so
    the number has to come back out of it. An unparseable URL means no
    obligation is recorded -- the same direction as every other failure in
    this feature, because a record that names no real issue can only produce
    a block nobody can discharge.
    """
    match = _ISSUE_NUMBER.search(issue_url or "")
    return int(match.group(1)) if match else None


BLOCKED_ON_PREREQUISITE = "blocked-on-prerequisite"
_BLOCKER = re.compile(r"^([\w.-]+/[\w.-]+)#(\d+)$")


def _parse_blocker(text: str) -> tuple[str, int] | None:
    """`OWNER/REPO#N` as (repo, number), or None (harmonic-forge#1381)."""
    match = _BLOCKER.match((text or "").strip())
    return (match.group(1), int(match.group(2))) if match else None


def _link_blocker(repo: str, issue: int, blocker: str) -> bool:
    """Write `issue` blocked_by `blocker` and confirm it by re-reading. True on OK.

    harmonic-forge#1381 AC2. The write takes the blocker's numeric REST `id`
    (sent with `-F`, so it is an integer). A duplicate returns 422 ("already
    been taken"), so the status code is never the verdict: the link counts
    only when a re-read of `blocked_by` lists the blocker."""
    blocker_repo, blocker_number = _parse_blocker(blocker)
    looked_up = _run(["gh", "api", f"repos/{blocker_repo}/issues/{blocker_number}",
                      "--jq", ".id"], check=False)
    blocker_id = (looked_up.stdout or "").strip()
    if looked_up.returncode != 0 or not blocker_id.isdigit():
        print(f"[GH] ERROR: --blocked-by {blocker} could not be read:\n"
              f"{looked_up.stderr}", file=sys.stderr)
        return False
    _run(["gh", "api", "-X", "POST",
          f"repos/{repo}/issues/{issue}/dependencies/blocked_by",
          "-F", f"issue_id={blocker_id}"], check=False)
    listed = _run(["gh", "api", f"repos/{repo}/issues/{issue}/dependencies/blocked_by",
                   "--jq", ".[].id"], check=False)
    if listed.returncode != 0 or blocker_id not in (listed.stdout or "").split():
        print(f"[GH] ERROR: the blocked_by link to {blocker} is not listed on "
              f"{repo}#{issue} after the write.", file=sys.stderr)
        return False
    return True


def _post_comment(repo: str, issue: str, body: str) -> subprocess.CompletedProcess:
    """POST one issue comment. A gh that cannot be started is a failed post,
    never an exception, so the post-create steps after it still run
    (harmonic-forge#1382 post-verdict finding 0)."""
    try:
        result = _run(["gh", "api", f"repos/{repo}/issues/{issue}/comments",
                       "-X", "POST", "-f", f"body={body}"], check=False)
    except OSError as exc:
        return subprocess.CompletedProcess([], 1, "", f"could not start gh: {exc}")
    gh_copy.posted(repo, int(issue), result.stdout or "")  # after a failure too: it may have landed
    return result


def _posted_login(stdout: str) -> str | None:
    """The `user.login` of a comment POST's JSON response, or None."""
    try:
        login = json.loads(stdout)["user"]["login"]
    except (ValueError, KeyError, TypeError):
        return None
    return login if isinstance(login, str) and login else None


def _discharge_repair(repo: str, issue: int) -> str:
    """harmonic-forge#1578: the exception path's literal discharge call
    (`discharge_command()` there names a handoff that is not owed)."""
    return (f"python3 -c 'import sys; sys.path.insert(0, \"{Path(__file__).resolve().parents[1] / 'hooks'}\"); "
            f"import handoff_owed; sys.exit(handoff_owed.discharge(\"{repo}\", {issue}) < 0)'")


def _discharged(repo: str, issue: int, repair: str) -> bool:
    """Clear the obligation; False, `repair` printed, on a failed store write (#1578 AC1)."""
    if handoff_owed.discharge(repo, issue) >= 0:
        return True
    print("[GH] ERROR: the comment is posted but the handoff obligation could not "
          f"be cleared from the store. Clear it with:\n  {repair}", file=sys.stderr)
    return False


def _refuse_awaiting_ui_grant(repo: str, issue: int, comments=None) -> str | None:
    """harmonic-forge#1680: why `awaiting-ui-grant` does not apply to `repo#issue`, or
    None. Off a home repo no UI line is owed; once the plan grant is recorded the
    handoff is owed now. A comment read that fails refuses (fail closed). `comments`
    is a thread already read by `ui_grant.issue_comments`. Lazy import, as
    `is_parking_milestone` does with `l1_post`."""
    import ui_grant
    if not ui_grant.imc_waiver.is_home_repo(repo):
        return f"no UI line is owed in {repo}; this exception does not apply"
    key = ui_grant.imc_waiver.issue_key(repo, issue) or f"{repo}#{issue}"
    try:
        thread = comments if comments is not None else ui_grant.issue_comments(repo, issue)
    # Sticky-wicket PATCH M1: any read error fails closed, gh failing to
    # start (an OSError) included.
    except (ui_grant.RecordRefused, OSError) as exc:
        return f"cannot read {repo}#{issue}'s comments to check for a UI plan grant: {exc}"
    recorded = ui_grant.find_record(thread, key, "plan")
    if recorded is not None:
        return (f"the UI plan grant is already recorded on {recorded.get('html_url') or repo}; "
                "post the handoff")
    return None


def ui_change_refusal(reason: str | None) -> str | None:
    """Why `reason` does not declare a UI change, or None (harmonic-forge#1680,
    operator D60, good faith). Sticky-wicket PATCH M2: one classifier, l1_post's.
    The line is extracted and read exactly as `l1_post.validate_ui_brand` reads a
    handoff's, so a value this claims as a UI change is one the handoff check
    sends to the plan grant, and `none` here is `none` there. Lazy import, as
    `is_parking_milestone` does with `l1_post`."""
    import l1_post
    import ui_grant
    match = ui_grant.UI_CHANGE_RE.search(reason or "")
    value = match.group("text").strip().strip("*").strip() if match else ""
    if not value or not l1_post.is_substantive(value) or re.fullmatch(r"<[^<>]*>", value):
        return ("--handoff-exception-reason must carry the draft handoff's filled "
                "`**UI change:** <what is replaced and what goes away>` line")
    if l1_post._UI_NONE.match(value):
        return ("the reason's `**UI change:**` is `none`; a handoff with no UI change "
                "is not waiting on a UI plan grant, so post it")
    return None


def _discharge_exception(args, issue: int, issue_url: str, unfinished: list | None = None):
    """Apply an R-0039 filing-bar exception, if one was claimed. True on OK.

    AC3: the reason is posted to the ISSUE and only then is the obligation
    cleared -- never to local state alone. The ordering is the point. If the
    comment fails to post, the obligation deliberately stands, so a claimed
    exception that left no public trace still blocks the turn.

    `argparse` already refuses `--handoff-exception` without a reason, so by
    the time this runs the pair is either both-absent or both-present.
    harmonic-forge#1578: each step runs in `_contained`, and a step that does not
    finish appends one `<step>: <what did not happen>; <repair>` entry (P2).
    """
    if not getattr(args, "handoff_exception", None):
        return True
    u, step = (unfinished if unfinished is not None else []), "R-0039 exception record"
    awaiting_ui = args.handoff_exception == handoff_owed.AWAITING_UI_GRANT
    if awaiting_ui and (refusal := _refuse_awaiting_ui_grant(args.repo, issue)) is not None:
        # harmonic-forge#1680: the issue exists, so the obligation standing is correct.
        print(f"[GH] ERROR: --handoff-exception {args.handoff_exception} refused: {refusal}\n"
              f"[GH] The handoff obligation on {issue_url} therefore STANDS.", file=sys.stderr)
        u.append(f"{step}: {args.handoff_exception} refused ({refusal}), so the obligation "
                 "stands; post the handoff")
        return False
    clear = _repair(lambda: _discharge_repair(args.repo, issue))
    watch_words = (f"run record_deferral.py --repo {args.repo} --issue {issue} --operator-login "
                   "with the login that posted the comment")
    recorded_kind = args.handoff_exception in deferral_store.RECORDED_EXCEPTIONS
    rest = (f"post the exception comment on {issue_url} by hand, "
            + (f"{watch_words}, " if recorded_kind else "") + f"then {clear}")
    # harmonic-forge#1381 AC2: the link before the reason comment; a failed
    # link leaves the obligation standing and posts no discharge.
    blocker = getattr(args, "blocked_by", None)
    if args.handoff_exception == BLOCKED_ON_PREREQUISITE:
        link = f"confirm or add it, then {rest}"
        linked = _contained(u, f"blocked_by link to {blocker}", link, _link_blocker, args.repo, issue, blocker)
        if not linked:
            print(f"[GH] The handoff obligation on {issue_url} therefore STANDS.",
                  file=sys.stderr)
            if linked is False:
                u.append(f"{step}: the blocked_by link to {blocker} is not confirmed on the issue "
                         "(lookup, write or re-read failed, see the [GH] line), so the exception "
                         f"comment and the obligation clear were not attempted; {link}")
            return False
    reason = args.handoff_exception_reason
    comment = (
        f"{deferral_store.DEFERRAL_HEADING} `{args.handoff_exception}`\n\n"
        f"No Lane 1 handoff accompanies this filing. R-0039 permits that for "
        f"this case, and requires the claim to be recorded rather than "
        f"assumed — this comment is that record (R-0352's deferral shape).\n\n"
        + ("**Reason given:** " if getattr(args, "defer_existing", None) is not None
           else "**Reason given at filing time:** ") + f"{reason}\n"
    )
    if awaiting_ui:
        # harmonic-forge#1680 step 4a: R-0352's trigger and owner, fixed.
        import ui_grant  # the guard above already imported it
        ui_key = ui_grant.imc_waiver.issue_key(args.repo, issue) or f"{args.repo}#{issue}"
        comment += (
            f"**Trigger:** the operator's UI plan grant recorded on this issue "
            f"(`## UI plan grant — {ui_key}`), after which the handoff is owed again\n"
            f"**Owner:** the operator (the `UI {ui_key}` line), then Lane 1 (the handoff)\n"
        )
    if recorded_kind:
        # harmonic-forge#1564: the release grammar, where the operator reads it.
        comment += f"\n{deferral_store.RELEASE_SENTENCE}\n"
    result = _contained(u, f"{step} comment", rest, _post_comment, args.repo, issue, comment)
    if result is None:
        return False
    if result.returncode != 0:
        print(f"[GH] ERROR: --handoff-exception was claimed but its reason "
              f"could not be posted to {issue_url}:\n{result.stderr}\n"
              f"[GH] The handoff obligation therefore STANDS. Re-run the "
              f"comment, or post the handoff.", file=sys.stderr)
        u.append(f"{step}: the comment was not posted, so the obligation stands; {rest}")
        return False
    if recorded_kind:
        # harmonic-forge#1564: Lane 1's belt watches this deferral for the
        # operator's `go`. The POST above carries no --jq, so its stdout is the
        # whole comment JSON, and its `user.login` is the filing login.
        login = _posted_login(result.stdout)
        # harmonic-forge#1578 P2: a command only when the login was read, else words.
        watch = (f"python3 tools/gh/record_deferral.py --repo {args.repo} --issue {issue} "
                 f"--operator-login {shlex.quote(login)}" if login else watch_words)
        recorded = _contained(u, "deferral watch record", watch, deferral_store.record_deferral,
                              args.repo, issue, "filing", operator_login=login)
        if recorded is False or (login is None and recorded is not None):
            what = ("the comment's login could not be read" if login is None
                    else "the watch entry was not written")
            print(f"[GH] ERROR: {what}; the belt will not watch {args.repo}#{issue} for a "
                  f"release until you {watch if login is None else 'run: ' + watch}", file=sys.stderr)
            u.append(f"deferral watch record: {what}, so the belt does not watch it; {watch}")
    # Operator D139 (sticky-wicket PATCH, epoch-1 pass 2): no reread after the
    # clear. The guard read above is the check; a grant recorded between it and
    # the clear in another session is the accepted race, and `ui_grant.py
    # record` re-owes the handoff when it lands after the clear.
    cleared = _contained(u, "obligation clear", clear, _discharged, args.repo, issue, clear)
    if not cleared:
        if cleared is False:
            u.append(f"{step}: the comment is posted but the obligation was not cleared; {clear}")
        return False
    print(f"[GH] R-0039 exception '{args.handoff_exception}' recorded on "
          f"{issue_url}; no handoff owed.")
    return True


def repo_filters_milestones(repo: str) -> bool:
    """harmonic-forge#1749: True when the belt filters `repo`'s candidates by
    milestone, i.e. its projects.toml entry carries a non-empty
    `active_milestones` (`watch_lane_posts._active_milestones`). Without it a
    posted handoff is queued at once, so a parked handoff is refused. An
    unreadable manifest is False: refuse rather than assume a filter."""
    from manifest import load
    try:
        projects = load()
    except Exception:
        return False
    return any(p.repo and p.repo.lower() == repo.strip().lower() and p.active_milestones
               for p in projects)


def parked_reason_refusal(reason: str) -> str | None:
    """Why `--parked-with-handoff REASON` cannot become the handoff's
    `--milestone-ack`, or None (harmonic-forge#1749): blank, a newline, or the
    reserved l1-post marker `l1_post.py` refuses in a milestone ack."""
    from l1_post import RESERVED_MARKER
    if not reason.strip():
        return "--parked-with-handoff needs a non-empty reason"
    if "\n" in reason or "\r" in reason:
        return "--parked-with-handoff takes a one-line reason"
    if RESERVED_MARKER in reason:
        return "--parked-with-handoff may not carry the reserved l1-post marker"
    return None


def is_parking_milestone(milestone: str, titles) -> bool:
    """harmonic-forge#1382: a parking milestone is an open one that is not
    the current release -- R-0404 refuses a handoff for it, so a filing into it
    may not owe one. Only called inside the `if milestones:` branch: a repo with
    no open milestones has no parking one. Lazy import: l1_post owns the
    current-release definition."""
    from l1_post import current_release_milestone
    return milestone != current_release_milestone(list(titles))


def _deferral_retry(args, issue: int) -> str:
    """The idempotent `--defer-existing` retry for this deferral."""
    return handoff_owed.discharge_command(args.repo, issue, {
        "kind": "deferral", "trigger": args.deferral_trigger, "owner": args.deferral_owner})


def _post_deferral(args, issue: int, issue_url: str) -> bool:
    """harmonic-forge#1382: a filing into a parking milestone posts the R-0352
    deferral comment (trigger, owner, record) and only then clears the
    handoff obligation -- `_discharge_exception`'s order, so a comment that
    fails to post leaves the obligation standing. True on OK."""
    comment = (
        f"## R-0352 deferral: parked in `{args.milestone}`\n\n"
        f"Filed into a parking milestone, so no Lane 1 handoff accompanies "
        f"this filing (R-0404 posts a handoff only for current-release work). "
        f"This comment is the deferral record.\n\n"
        f"**Trigger:** {args.deferral_trigger.strip()}\n"
        f"**Owner:** {args.deferral_owner.strip()}\n"
        f"**Record:** this comment.\n"
    )
    result = _post_comment(args.repo, issue, comment)
    if result.returncode != 0:
        retry = _repair(lambda: _deferral_retry(args, issue))
        print(f"[GH] ERROR: the R-0352 deferral could not be posted to "
              f"{issue_url}:\n{result.stderr}\n[GH] The handoff obligation "
              f"therefore STANDS. Retry the deferral on the existing issue "
              f"(no second filing):\n  {retry}", file=sys.stderr)
        return False
    if not _discharged(args.repo, issue, _repair(lambda: _deferral_retry(args, issue))):
        return False
    print(f"[GH] R-0352 deferral recorded on {issue_url} (parked in "
          f"{args.milestone}); no handoff owed.")
    return True


DEFERRAL_HEADING = "## R-0352 deferral"


def _defer_existing(args) -> int:
    """harmonic-forge#1382 C2: retry the R-0352 deferral for an issue that
    already exists, with no second filing. Refuses unless the issue's live
    milestone is a later numbered release or `Later`. Idempotent: a deferral comment already on the
    issue (a POST that timed out after the server accepted it) discharges the
    obligation without posting again. 0 on discharge, 1 otherwise."""
    issue = args.defer_existing
    got = _run(["gh", "api", f"repos/{args.repo}/issues/{issue}", "--jq",
                "[.html_url, (.milestone.title // \"\")] | @tsv"], check=False)
    if got.returncode != 0 or not got.stdout.strip():
        print(f"[GH] ERROR: cannot read {args.repo}#{issue}: {got.stderr.strip()}",
              file=sys.stderr)
        return 1
    issue_url, _, milestone = got.stdout.strip().partition("\t")
    titles = fetch_milestones(args.repo)
    if not milestone or not is_parking_milestone(milestone, titles):
        print(f"[GH] ERROR: {args.repo}#{issue} is in {milestone or 'no milestone'!r}, not a "
              "parking milestone; a deferral does not discharge it (post its handoff).",
              file=sys.stderr)
        return 1
    from release_milestone import is_release_title
    if milestone != "Later" and not is_release_title(milestone):  # harmonic-forge#2254
        print(f"[GH] ERROR: {args.repo}#{issue} is in {milestone!r}: it is not a numbered "
              "release. Move the issue to a numbered release, or to 'Later', then retry.",
              file=sys.stderr)
        return 1
    comments = _run(["gh", "api", "--paginate",
                     f"repos/{args.repo}/issues/{issue}/comments?per_page=100",
                     "--jq", ".[].body"], check=False)
    if comments.returncode != 0:
        print(f"[GH] ERROR: cannot read the comments of {args.repo}#{issue}: "
              f"{comments.stderr.strip()}", file=sys.stderr)
        return 1
    if any(line.startswith(DEFERRAL_HEADING) for line in comments.stdout.splitlines()):
        if not _discharged(args.repo, issue, _deferral_retry(args, issue)):
            return 1
        print(f"[GH] the R-0352 deferral is already on {issue_url}; obligation cleared.")
        return 0
    args.milestone = milestone
    return 0 if _post_deferral(args, issue, issue_url) else 1


def _defer_existing_ui(args) -> int:
    """harmonic-forge#1680: claim `awaiting-ui-grant` for an issue that already
    exists. Refuses a parking milestone (its route is the R-0352 deferral), then
    runs the guard BEFORE the idempotency shortcut, so a re-run after
    `ui_grant.py record` re-owed the handoff refuses instead of clearing it
    again. An exception comment already on the issue discharges without a
    second post. 0 on discharge, 1 otherwise."""
    import ui_grant
    issue = args.defer_existing
    got = _run(["gh", "api", f"repos/{args.repo}/issues/{issue}", "--jq",
                "[.html_url, (.milestone.title // \"\")] | @tsv"], check=False)
    if got.returncode != 0 or not got.stdout.strip():
        print(f"[GH] ERROR: cannot read {args.repo}#{issue}: {got.stderr.strip()}",
              file=sys.stderr)
        return 1
    issue_url, _, milestone = got.stdout.strip().partition("\t")
    titles = fetch_milestones(args.repo)
    if milestone and titles and is_parking_milestone(milestone, titles):
        print(f"[GH] ERROR: {args.repo}#{issue} is in the parking milestone {milestone!r}; "
              "its route is the R-0352 deferral (--deferral-trigger/--deferral-owner), not "
              f"--handoff-exception {args.handoff_exception}.", file=sys.stderr)
        return 1
    try:
        thread = ui_grant.issue_comments(args.repo, issue)
    except (ui_grant.RecordRefused, OSError) as exc:  # M1: gh failing to start refuses too
        thread, read_error = None, exc
    refusal = (_refuse_awaiting_ui_grant(args.repo, issue, thread) if thread is not None
               else f"cannot read {args.repo}#{issue}'s comments: {read_error}")
    if refusal is not None:
        print(f"[GH] ERROR: --handoff-exception {args.handoff_exception} refused: {refusal}\n"
              f"[GH] The handoff obligation on {issue_url}, if any, STANDS.", file=sys.stderr)
        return 1
    heading = f"{deferral_store.DEFERRAL_HEADING} `{args.handoff_exception}`"
    if any((c.get("body") or "").replace("\r\n", "\n").split("\n", 1)[0] == heading
           for c in thread):
        if not _discharged(args.repo, issue, _discharge_repair(args.repo, issue)):
            return 1
        print(f"[GH] the {args.handoff_exception} exception is already on {issue_url}; "
              "obligation cleared.")
        return 0
    return 0 if _discharge_exception(args, issue, issue_url) is True else 1


def create_issue(repo: str, title: str, body: str, labels: list[str],
                 milestone_number: int | None = None) -> str | None:
    create_cmd = [
        "gh", "api", f"repos/{repo}/issues", "-X", "POST",
        "-f", f"title={title}",
        "-f", f"body={body or '*Created via mise gh-new-issue*'}",
    ]
    for label in labels:
        create_cmd += ["-f", f"labels[]={label}"]
    # harmonic-forge#283 NC3: REST's issue-create takes the milestone NUMBER,
    # not its title ("null or string or integer — the number of the
    # milestone"), so the caller resolves title -> number before this point.
    if milestone_number is not None:
        create_cmd += ["-f", f"milestone={milestone_number}"]
    result = _run(create_cmd, check=False)
    if result.returncode != 0:
        print(f"[GH] Failed to create issue:\n{result.stderr}", file=sys.stderr)
        return None

    issue_url = gh_copy.filed(repo, result.stdout)
    print(f"[GH] Created issue: {issue_url}")
    return issue_url


# harmonic-forge#107: the board a repo's issues belong on is a property of the
# REPO, not of whichever shell happened to invoke this. Resolving it from
# $GH_PROJECT_OWNER/$GH_PROJECT_NUMBER meant a session working out of HRSE2
# filed harmonic-forge issues straight onto board #1 -- silently, because the
# add succeeded, just onto the wrong board.
#
# Exhaustive by design, and unmapped is a hard failure rather than a fallback.
# A default would reintroduce exactly the silent-misroute this fixes: a new
# repo would quietly inherit some other project's board. Adding a repo here is
# a one-line change and a deliberate act.
#
# A board is per VENTURE, not per repo: cymagraph-infra's items live on board #1
# alongside hrse's (hrse#979) because those repos ship one CymaGraph release.
# openclaw-projects has its own #4 (harmonic-forge#605) -- it is its own
# venture, feeding the products while belonging to none.
def _load_repo_boards() -> dict[str, tuple[str, str]]:
    """From `projects.toml` (harmonic-forge#498), not a local copy.

    This dict and `repo_hygiene.py`'s `_REPO_BOARDS` were verbatim duplicates
    -- the latter's own comment said so -- so onboarding a repo meant editing
    two files and forgetting one meant issues filed onto the wrong board,
    silently, which is the failure harmonic-forge#107 fixed once already.
    """
    sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "onboard"))
    from manifest import repo_boards

    return repo_boards()


REPO_BOARDS: dict[str, tuple[str, str]] = _load_repo_boards()


def refuse_overlay_only_board(repo: str, step: str) -> None:
    """`manifest_invoking.refuse_board_ci` as a `[GH]` SystemExit (ruling D13)."""
    import manifest_invoking  # harmonic-forge#1579: the D13 guard only
    try:
        manifest_invoking.refuse_board_ci(repo, step)
    except manifest_invoking.OverlayOnlyRefusal as exc:
        raise SystemExit(f"[GH] {exc}") from None
    except manifest_invoking.ManifestError:
        return  # not overlay-only: the caller's own refusal stands


def resolve_board_for_repo(repo: str) -> tuple[str, str]:
    """Board (owner, number) for a repo. Fails loudly if unmapped.

    Deliberately raises rather than returning None: every caller that reaches
    here has already decided a board is wanted, so a soft failure would just
    reproduce the silent no-board case this issue exists to remove.

    `REPO_BOARDS` keys are lowercased (`manifest.normalize_repo`), because
    `--repo` is a real GitHub owner/name and GitHub repo names are
    case-insensitive. Every repo onboarded so far happened to be all-lowercase
    already, so an exact-match lookup here never surfaced the mismatch until
    LeasePAL-ML/LeasePAL-App-Prototype (harmonic-forge#800) -- the first
    mixed-case one.

    A repo known only from its forge.toml refuses by name (harmonic-forge#1579
    ruling D13, `manifest_invoking.refuse_board_ci`).
    """
    try:
        return REPO_BOARDS[repo.strip().lower()]
    except KeyError:
        refuse_overlay_only_board(repo, "board item-add")
        raise SystemExit(
            f"[GH] No project board mapped for {repo!r}.\n"
            f"[GH] Known repos: {', '.join(sorted(REPO_BOARDS))}.\n"
            f"[GH] Add it to projects.toml in harmonic-forge (NOT to gh_issue.py -- REPO_BOARDS is computed from that manifest since harmonic-forge#498), or pass "
            f"--project-owner/--project-number explicitly to override."
        ) from None


def rest_runner(cmd: list[str], owner: str) -> subprocess.CompletedProcess:
    """`_run_board` in the shape `board_rest` calls (harmonic-forge#2055)."""
    return _run_board(cmd, check=False, owner=owner)


def _rest_fields(owner: str, number: str, names: Iterable[str]) -> list[dict] | None:
    """The board's fields over REST, or None when the caller must use GraphQL.
    `names` are the fields the caller needs."""
    if not board_rest.applies(owner):
        return None
    try:
        return board_rest.fields(rest_runner, owner, number, names)
    except board_rest.RestUnavailable as exc:
        board_rest.note_fallback(exc)
        return None


def _project_id(project_owner: str, project_number: str) -> str | None:
    """The project's GraphQL id, which only a GraphQL write needs."""
    view_result = _run_board(
        ["gh", "project", "view", project_number, "--owner", project_owner, "--format", "json"],
        check=False,
    )
    if view_result.returncode != 0:
        print(f"[GH] project view failed:\n{view_result.stderr}", file=sys.stderr)
        return None
    try:
        return json.loads(view_result.stdout)["id"]
    except (json.JSONDecodeError, KeyError) as exc:
        print(f"[GH] Could not parse project id: {exc}", file=sys.stderr)
        return None


def _fetch_project_context(project_owner: str, project_number: str,
                           names: Iterable[str]) -> dict | None:
    """The board's fields and project id, read once and shared by every field
    write in a single `add_to_board()` invocation (harmonic-forge#203).
    `names` are the fields the caller will write.

    Fields read over REST (harmonic-forge#2055) leave `project_id` None:
    `resolve_project_id` reads it on its first call and keeps the answer, a
    failure included."""
    resolve = functools.cache(lambda: _project_id(project_owner, project_number))
    rest_fields = _rest_fields(project_owner, project_number, names)
    if rest_fields is not None:
        return {"project_id": None, "fields": rest_fields, "resolve_project_id": resolve}
    project_id = resolve()
    if project_id is None:
        return None

    fields_result = _run_board(
        ["gh", "project", "field-list", project_number, "--owner", project_owner, "--format", "json",
         "--limit", str(FILING_FIELD_LIST_LIMIT)],
        check=False,
    )
    if fields_result.returncode != 0:
        print(f"[GH] field-list failed:\n{fields_result.stderr}", file=sys.stderr)
        return None
    try:
        fields = json.loads(fields_result.stdout)["fields"]
    except (json.JSONDecodeError, KeyError) as exc:
        print(f"[GH] Could not parse field list: {exc}", file=sys.stderr)
        return None

    return {"project_id": project_id, "fields": fields, "resolve_project_id": resolve}


#: harmonic-forge#1748: the board fields a filing must carry wherever the
#: target board defines them, as (flag, field name). Equal to
#: `l1_post.BOARD_FIELDS_REQUIRED` (a test asserts it), because the handoff that
#: must follow the filing (R-0039) is refused without each of them.
FILING_REQUIRED_FIELDS = (("tier", "Tier"), ("theme", "Theme"), ("venture", "Venture"))
#: The `gh project field-list` page size, as `l1_post.FIELD_LIST_LIMIT`.
FILING_FIELD_LIST_LIMIT = 100


def board_option_error(fields: list[dict], name: str, value: str) -> str | None:
    """Why `value` cannot be written to field `name`, or None. Read from the
    live field list, never a hardcoded enum (harmonic-forge#300). Shared by the
    pre-create filing check and `board_fields.py set` (harmonic-forge#1748)."""
    field = next((f for f in fields if f.get("name") == name), None)
    if field is None:
        return f"the board defines no {name!r} field"
    options = [str(o.get("name", "")) for o in (field.get("options") or [])]
    if value.strip().lower() not in {o.strip().lower() for o in options}:
        return f"{name} has no option {value!r}. Valid options: {', '.join(sorted(options)) or '(none)'}"
    return None


def _graphql_filing_fields(owner: str, number: str) -> tuple[list[dict] | None, str]:
    """`(fields, "")` from one `field-list` read, or `(None, why)`."""
    result = _run_board(["gh", "project", "field-list", number, "--owner", owner,
                         "--format", "json", "--limit", str(FILING_FIELD_LIST_LIMIT)],
                        check=False, owner=owner)
    if result.returncode != 0:
        return None, (result.stderr or "").strip() or f"exit {result.returncode}"
    try:
        payload = json.loads(result.stdout)
        fields = payload["fields"]
        names = {str(field["name"]) for field in fields}
        total = payload.get("totalCount")
    except (json.JSONDecodeError, KeyError, TypeError):
        return None, "unexpected response shape"
    if not names:
        return None, "empty field list"
    if total is not None and total != len(fields):
        return None, f"{len(fields)} of {total} fields returned"
    if len(fields) >= FILING_FIELD_LIST_LIMIT:
        return None, f"{len(fields)} fields, the read limit"
    return fields, ""


def filing_board_field_errors(owner: str, number: str,
                              values: dict[str, str | None]) -> list[str]:
    """harmonic-forge#1748: every reason this filing's Tier/Theme/Venture would
    later fail the handoff's board-field gate, read before the issue exists.

    `values` maps each flag in FILING_REQUIRED_FIELDS to its value (None when
    omitted). A field the board does not define is not required, as in
    `l1_post.validate_board_fields_set`. A failed field-list read is one error
    and is never read as "the board defines no fields" (AC4).
    """
    board = f"{owner}#{number}"
    fields = _rest_fields(owner, number, [name for _flag, name in FILING_REQUIRED_FIELDS])
    if fields is None:
        fields, why = _graphql_filing_fields(owner, number)
        if fields is None:
            return [f"cannot read the field list of board {board} ({why}), so its required "
                    "Tier/Theme/Venture could not be checked; nothing was filed"]
    names = {str(field["name"]) for field in fields}
    errors: list[str] = []
    for flag, name in FILING_REQUIRED_FIELDS:
        value = values.get(flag)
        if name not in names:
            # Not required here, but a value given for it cannot be written
            # after creation either (preclose pass 1), so it refuses now.
            if value is not None:
                errors.append(f"--{flag}: board {board} defines no {name!r} field; "
                              f"drop --{flag}")
            continue
        if value is None:
            field = next(f for f in fields if str(f.get("name")) == name)
            options = sorted(str(o.get("name", "")) for o in (field.get("options") or []))
            errors.append(f"--{flag} is required: board {board} defines {name}, and l1_post.py "
                          f"refuses a handoff without it. Valid options: "
                          f"{', '.join(options) or '(none)'}")
            continue
        problem = board_option_error(fields, name, value)
        if problem:
            errors.append(f"--{flag}: {problem}")
    return errors


def rest_write(rest_item: board_rest.Item | None, field: dict, value: str | float) -> bool:
    """Write one field over REST; False when the caller must use GraphQL."""
    if rest_item is None or field.get("rest_id") is None:
        return False
    try:
        board_rest.set_field(rest_runner, rest_item, field, value)
    except board_rest.RestUnavailable as exc:
        board_rest.note_fallback(exc)
        return False
    return True


def _set_single_select(item_id: str, project_id: str | None, fields: list[dict],
                        field_name: str, value: str, *, owner: str,
                        rest_item: board_rest.Item | None = None,
                        resolve_project_id: Callable[[], str | None] | None = None) -> bool:
    """Set a project item's single-select field by name, matching the
    option case-insensitively (harmonic-forge#308). Shared by Status/Tier/
    Theme/Venture (harmonic-forge#329 folded the once-separate
    `_set_status_todo` in here -- same shape as `_set_tier`'s, just with a
    literal field name and value instead of both).

    Option lists are read live from `fields` (see `_fetch_project_context`),
    never hardcoded: harmonic-forge#300 established that editing a
    single-select's options wipes every existing assignment, so a
    hardcoded enum here would drift from the real board and a "fix" to
    realign it would be destructive.

    `owner` is the board's owner and is required (harmonic-forge#1681
    sticky-wicket PATCH): `item-edit` names only a project id, so without it
    `projects_env` would hand the vitalharmony projects token to another
    account's board write.

    harmonic-forge#2055: REST first when the caller has the REST item and the
    fields came over REST. `resolve_project_id` is called only when that did
    not write and `project_id` is None.
    """
    value_norm = value.strip().lower()
    field = next((f for f in fields if f.get("name") == field_name), None)
    if field is None:
        print(f"[GH] No {field_name!r} field on the project", file=sys.stderr)
        return False
    option = next(
        (o for o in (field.get("options") or [])
         if str(o.get("name", "")).strip().lower() == value_norm),
        None,
    )
    if option is None:
        available = ", ".join(sorted(o.get("name", "") for o in (field.get("options") or [])))
        print(
            f"[GH] {field_name} field has no option {value!r}. "
            f"Available: {available or '(none)'}",
            file=sys.stderr,
        )
        return False
    if rest_write(rest_item, field, option["id"]):
        print(f"[GH] Set {field_name} = {value.strip()}")
        return True
    if project_id is None and resolve_project_id is not None:
        project_id = resolve_project_id()
    if project_id is None:
        print(f"[GH] Setting {field_name} failed: the project id could not be read", file=sys.stderr)
        return False
    cmd = [
        "gh", "project", "item-edit",
        "--project-id", project_id,
        "--id", item_id,
        "--field-id", field["id"],
        "--single-select-option-id", option["id"],
    ]
    edit_result = _run_board(cmd, check=False, owner=owner)
    if edit_result.returncode != 0:
        # harmonic-forge#263 AC3: name the exact repair command. Every id
        # is already resolved at this point, so the failing invocation is
        # itself the fix -- the common cause is a transient GraphQL quota
        # blip, where re-running it succeeds immediately.
        print(
            f"[GH] Setting {field_name} failed:\n{edit_result.stderr}\n"
            f"[GH] Repair by re-running:\n  {shlex.join(cmd)}",
            file=sys.stderr,
        )
        return False
    print(f"[GH] Set {field_name} = {value.strip()}")
    return True


def _set_tier(item_id: str, project_id: str | None, fields: list[dict], tier: str, *,
              owner: str, rest_item: board_rest.Item | None = None,
              resolve_project_id: Callable[[], str | None] | None = None) -> bool:
    """Set the project item's Tier field (harmonic-forge#257).

    The legacy numeric `Estimate` fallback is gone. It existed so the rename
    could be non-atomic across two repos and two boards; both boards are
    migrated and the field itself was deleted in hrse#966, so the fallback
    could only ever have written to a field that no longer exists.
    """
    return _set_single_select(item_id, project_id, fields, "Tier", tier, owner=owner,
                              rest_item=rest_item, resolve_project_id=resolve_project_id)


def set_tier(item_id: str, project_owner: str, project_number: str, tier: str) -> bool:
    """Standalone convenience wrapper for ad-hoc/backfill use (fetches its
    own project context) — `add_to_board()` uses the shared-context path
    above instead, since it may also be setting Status in the same call."""
    ctx = _fetch_project_context(project_owner, project_number, ["Tier"])
    if ctx is None:
        return False
    return _set_tier(item_id, ctx["project_id"], ctx["fields"], tier, owner=project_owner,
                     resolve_project_id=ctx.get("resolve_project_id"))


#: harmonic-forge#468: the targeted lookup that replaced a 5000-item scan.
#:
#: Roughly one GraphQL complexity point — it can only ever return this one
#: issue's project items — against hundreds for the board scan this used to do.
_ITEM_ID_QUERY = """
query($owner: String!, $repo: String!, $number: Int!) {
  repository(owner: $owner, name: $repo) {
    issue(number: $number) {
      projectItems(first: 10) {
        nodes { id project { number owner { ... on User { login } ... on Organization { login } } } }
      }
    }
  }
}
"""


def _rest_add(issue_url: str, project_owner: str, project_number: str) -> board_rest.Item | None:
    """The issue's board item, added over REST or, when another writer already
    added it, found over REST; None when the caller must use GraphQL."""
    match = re.search(r"github\.com/([^/]+/[^/]+)/issues/(\d+)", issue_url)
    if not match or not board_rest.applies(project_owner):
        return None
    board, issue = (rest_runner, project_owner, project_number), (match[1], int(match[2]))
    try:
        item = board_rest.add_issue(*board, *issue)
        print(f"[GH] Added issue to board #{project_number} (owner: {project_owner})")
        return item
    except board_rest.RestUnavailable as exc:
        board_rest.note_fallback(exc, "looking for an item another writer added")
    try:
        item = board_rest.find_item(*board, *issue)
    except board_rest.RestUnavailable as exc:
        board_rest.note_fallback(exc)
        return None
    if item is not None:
        print(f"[GH] Already on board #{project_number} (added by another writer); setting fields on the existing item")
    return item


def _find_existing_item(issue_url: str, project_owner: str, project_number: str) -> str | None:
    """Project item id for an issue already on the board, or None.

    Only called after `item-add` failed, so this is the rare path — but it used
    to pull **every item on the board** (`--limit 5000`) to find one issue by
    URL, which is precisely the "what is X for issue N" shape harmonic-forge#468
    exists to make cheap. The board scan is gone; this asks the issue directly.

    Derives owner/repo/number from the issue URL rather than taking them as
    parameters, so no caller has to change.
    """
    match = re.search(r"github\.com/([^/]+)/([^/]+)/issues/(\d+)", issue_url)
    if not match:
        return None
    repo_owner, repo_name, issue_number = match.groups()

    result = _run_board(
        ["gh", "api", "graphql",
         "-f", f"query={_ITEM_ID_QUERY}",
         "-F", f"owner={repo_owner}", "-F", f"repo={repo_name}",
         "-F", f"number={int(issue_number)}"],
        check=False, owner=project_owner,
    )
    if result.returncode != 0:
        return None
    try:
        payload = json.loads(result.stdout)
        issue = (payload.get("data") or {}).get("repository", {}).get("issue")
        nodes = ((issue or {}).get("projectItems") or {}).get("nodes") or []
    except (json.JSONDecodeError, KeyError, TypeError, AttributeError):
        return None
    for node in nodes:
        project = node.get("project") or {}
        owner = str((project.get("owner") or {}).get("login") or "")
        # harmonic-forge#992: a board number is unique only within its owner, so
        # another owner's same-numbered item must not receive this board's writes.
        if (str(project.get("number")) == str(project_number)
                and owner.lower() == project_owner.lower()):
            return node.get("id")
    return None


#: harmonic-forge#1232 (sticky-wicket): what the filing computed and whether the board
#: took it. One check in `main_with_route_check`'s `finally` prints `route: unavailable` for every exit
#: that skips the Path write, including exits nobody has written yet.
_ROUTE_STATE: dict = {"path": None, "written": False}


def _print_route_unwritten() -> None:
    if _ROUTE_STATE["path"] is not None and not _ROUTE_STATE["written"]:
        print(f"[GH] route: unavailable — Path={_ROUTE_STATE['path']} was not written "
              f"(the filing stopped before the board took it; see the messages above)", file=sys.stderr)


def _escape_of_repo(key: str) -> str | None:
    """The repo a repo-prefixed key (`F1230`) names, from batch_auth's prefix
    map (the one the BATCH keys already use), or None when it is not one.
    Uppercase only: a lowercase prefix is refused, never guessed, and so is a
    zero number (`F0`), which names no issue (harmonic-forge#1256)."""
    match = re.fullmatch(r"([A-Z])([1-9]\d*)", key or "")
    if not match:
        return None
    sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "hooks"))
    import batch_auth
    return batch_auth._PREFIX_TO_REPO.get(match.group(1))


def _record_escape(repo: str, issue_number: int, key: str) -> None:
    """harmonic-forge#1248: one `escape.filed` event for the new issue. Fail-open,
    the route record's contract: a telemetry failure prints one line and never
    fails the filing."""
    try:
        telemetry = str(Path(__file__).resolve().parents[1] / "telemetry")
        if telemetry not in sys.path:
            sys.path.insert(0, telemetry)
        import archive
        import emit as telemetry_emit
        origin = archive.origin_for_repo(repo)
        event = {
            "ts": datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ"),
            "source": "manual", "repo": repo, "issue": issue_number,
            "account": origin.account, "org": origin.org,
            "actor": "lane1:gh-issue", "event_type": "escape.filed",
            "subject_kind": "escape", "subject_id": f"{repo}#{issue_number}:escape-of:{key}",
            "provenance": "manual", "attrs": {"escape_of_key": key},
        }
        counts = telemetry_emit.emit([event])
        if counts.get("rejected"):
            raise RuntimeError(f"rejected: {counts['rejected']}")
    except Exception as exc:
        print(f"[GH] escape-of: not recorded — {type(exc).__name__}: {" ".join(str(exc).split())}",
              file=sys.stderr)  # one line, whatever the message holds (harmonic-forge#1256)


def _route_at_filing(repo: str, body: str, labels: list[str], issue_number: int,
                     unfinished: list[str] | None = None) -> str | None:
    """harmonic-forge#1232: the filing checkpoint of semantic routing.

    Evaluates the route from the body's backticked paths and the filing's labels,
    records one `checkpoint=filing` event, and returns the Path option ("1", "2"
    or "3") for the board write. Shadow only, and fail-open: a routing error
    prints `route: unavailable` and the issue is filed and boarded as before.
    The imports live here so even a broken routing module cannot stop a filing.
    harmonic-forge#1578: a computed route whose record fails is an unfinished step.
    """
    try:
        sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "routing"))
        import gates
        import route_store
        import scope
        _ROUTE_STATE.update(path=None, written=False)
        unparsed = scope.unparsed_spans(body)
        if unparsed:
            # Fail closed: a path-like span that cannot be read must never lower the route.
            route = gates.Route(1, "unparsed-path", f"path-like span could not be read: {unparsed[0]}")
        else:
            route = gates.evaluate(scope.scope_for_filing(repo, body, labels))
    except Exception as exc:
        print(f"[GH] route: unavailable — {type(exc).__name__}: {exc}", file=sys.stderr)
        return None
    try:
        route_store.record(f"{repo}#{issue_number}", route, decider=route.gate_id, checkpoint="filing")
    except Exception as exc:
        # P2: tighten-only, so a stricter route recorded since is never loosened.
        rerun = _repair(lambda: "python3 -c " + shlex.quote(
            f"import sys; sys.path.insert(0, {str(Path(gates.__file__).parent)!r}); import gates, "
            f"route_store; route_store.record_if_not_looser({f'{repo}#{issue_number}'!r}, "
            f"gates.{route!r}, decider={route.gate_id!r}, checkpoint='filing')"))
        print(f"[GH] route: not recorded — {type(exc).__name__}: {exc}\n  {rerun}", file=sys.stderr)
        if unfinished is not None:
            unfinished.append(f"route filing checkpoint: not recorded; {rerun}")
    _ROUTE_STATE["path"] = str(route.path)
    return str(route.path)


#: Each field's reason after "was requested but not written." Not warnings:
#: each exits non-zero (harmonic-forge#263, #308, #1578).
_FIELD_REASONS = {"Path": "Path is the semantic route's board field (harmonic-forge#1232).",
                  "Status": "The item was added but needs manual triage.",
                  "Tier": "The model-tier gate reads an unset Tier as 'does not escalate'.",
                  "Theme": "Theme is a required reporting-slice field (hrse#966).",
                  "Venture": "Venture is a required reporting-slice field (hrse#966)."}


#: The board fields a filing writes, in write order (harmonic-forge#1578 P3).
_BOARD_FIELDS = ("Path", "Status", "Tier", "Theme", "Venture")


def _requested(route_path: str | None, tier: str | None, theme: str | None,
               venture: str | None) -> dict[str, str]:
    """This filing's board writes, `_BOARD_FIELDS` order: Path only when a route was computed."""
    values = (route_path, STATUS_OPTION_NAME, tier, theme, venture)
    return {name: v for name, v in zip(_BOARD_FIELDS, values, strict=True) if v is not None}


def _not_attempted(requested) -> str:
    """The one "not attempted" text for every board early return (P3)."""
    return "/".join(f for f in _BOARD_FIELDS if f in requested) + " not attempted"


def add_to_board(issue_url: str, project_owner: str, project_number: str, tier: str | None,
                  theme: str | None = None, venture: str | None = None,
                  route_path: str | None = None, failures: list[str] | None = None) -> bool:
    """True when every requested write landed. harmonic-forge#1578: each requested
    field is attempted, and each failure is printed and appended to `failures`."""
    local = failures if failures is not None else []
    fields = _requested(route_path, tier, theme, venture)
    before, skipped = len(local), _not_attempted(fields)
    rest_item = _rest_add(issue_url, project_owner, project_number)  # harmonic-forge#2055
    # --format json returns the item id directly, no item-list scan.
    add_cmd = [
        "gh", "project", "item-add", project_number,
        "--owner", project_owner,
        "--url", issue_url,
        "--format", "json",
    ]
    add_result = None if rest_item is not None else _run_board(add_cmd, check=False)
    if add_result is None:
        item_id = rest_item.node_id
    elif add_result.returncode != 0:
        # hrse#883: a repo-level auto-add can win the race ("Content already
        # exists"). The item existing is the state wanted; recover its id and
        # carry on to the field writes, never leave it with Tier unset.
        item_id = _find_existing_item(issue_url, project_owner, project_number)
        if item_id is None:
            print(f"[GH] Warning: created issue but failed to add to board:\n{add_result.stderr}", file=sys.stderr)
            local.append(f"board add: not added, so {skipped}; add {issue_url} to board "
                         f"#{project_number} and set them by hand")
            return False
        print(f"[GH] Already on board #{project_number} (added by another writer); setting fields on the existing item")
    else:
        try:
            item_id = json.loads(add_result.stdout)["id"]
        except (json.JSONDecodeError, KeyError, TypeError) as exc:
            print(f"[GH] Warning: added to board but could not parse item id: {exc}", file=sys.stderr)
            local.append(f"board add: the item id could not be read, so {skipped}; "
                         "set them on the board by hand")
            return False

        print(f"[GH] Added issue to board #{project_number} (owner: {project_owner})")

    ctx = _contained(local, "board add", f"the item is on board #{project_number} but its fields "
                     f"could not be read, so {skipped}; set them by hand",
                     _fetch_project_context, project_owner, project_number, list(fields))
    if ctx is None:
        if len(local) == before:
            print("[GH] Warning: added to board but could not fetch project context — needs manual triage", file=sys.stderr)
            local.append(f"board add: no project context, so {skipped}; set them on the board by hand")
        return False

    # harmonic-forge#1232: Path runs first, so a later write's failure cannot skip
    # it. harmonic-forge#1578: one failed (or raising) write never skips the next,
    # and each, Path included, is reported with the repair for what stopped it.
    for name, value in fields.items():
        call = ((_set_tier, item_id, ctx["project_id"], ctx["fields"], value) if name == "Tier"
                else (_set_single_select, item_id, ctx["project_id"], ctx["fields"], name, value))
        done = _contained(local, f"{name}={value}", "set it on the board by hand", *call,
                          owner=project_owner, rest_item=rest_item,
                          resolve_project_id=ctx.get("resolve_project_id"))
        if done and name == "Path":
            _ROUTE_STATE["written"] = True
        elif done is False:
            fix = _repair(_field_repair, ctx["fields"], name, value)
            print(f"[GH] ERROR: {name}={value} was requested but not written. "
                  f"{_FIELD_REASONS[name]} Repair: {fix}", file=sys.stderr)
            local.append(f"{name}={value}: not written; {fix}")
    return len(local) == before


def _field_repair(fields: list[dict], name: str, value: str) -> str:
    """harmonic-forge#1578: the repair for an unwritten field, from the check that
    stopped it, in words (P2)."""
    field = next((f for f in fields if f.get("name") == name), None)
    if field is None:
        return f"the board has no {name} field; add it, then set {name}={value} by hand"
    if not any(str(o.get("name", "")).strip().lower() == value.strip().lower()
               for o in field.get("options") or []):
        return f"the {name} field has no {value!r} option (listed above); set {name} by hand"
    return f"the item-edit failed (see the [GH] line); set {name}={value} on the board by hand"


# --- harmonic-forge#1751: --handoff-file, filing and handoff in one pass ------

#: The registry path `_preflight` keys this tool's precheck receipt by.
TOOL_PATH = "tools/gh/gh_issue.py"
MISE_TASK = "gh-new-issue"


def gate_argv(argv: list[str] | None = None) -> list[str]:
    """The argv the PreToolUse gate fingerprints (F1751 preclose pass 1, the
    harmonic-forge#1905 shape of `post_comment.gate_argv`). Under `mise run
    gh-new-issue` the wrapper writes `--repo "$GH_REPO"` first, which the caller
    never typed, so it is dropped here; the repo is bound through the receipt's
    `extra` instead."""
    argv = list(sys.argv[1:] if argv is None else argv)
    if os.environ.get("MISE_TASK_NAME") == MISE_TASK and len(argv) >= 2 and argv[0] == "--repo":
        return argv[2:]
    return argv


def _handoff_file_flag_errors(refuse, args) -> bool:
    """Refuse a malformed --handoff-file combination from argv alone, before
    any read; True when this is a --handoff-file filing."""
    if args.handoff_file is None:
        used = [flag for flag, given in (
            ("--plan-first", args.plan_first is not None), ("--mutates-live", args.mutates_live),
            ("--cross-repo", args.cross_repo)) if given]
        if used:
            refuse(f"{', '.join(used)}: valid only with --handoff-file (harmonic-forge#1751).")
        return False
    if args.defer_existing is not None:
        refuse("--handoff-file files a new issue; --defer-existing files nothing. "
                     "Pass one (harmonic-forge#1751).")
    if args.plan_first is None:
        refuse("--handoff-file requires --plan-first true|false, the handoff's R-0244 "
                     "declaration that l1-post requires (harmonic-forge#1751).")
    if args.handoff_exception:
        refuse("--handoff-file posts the handoff; --handoff-exception claims none is owed. "
                     "Pass one (harmonic-forge#1751).")
    if args.deferral_trigger or args.deferral_owner:
        refuse("--handoff-file posts the handoff; the deferral pair parks the issue with "
                     "none. Pass one (harmonic-forge#1751).")
    if args.parked_with_handoff is not None:
        refuse("--handoff-file posts the handoff now; --parked-with-handoff keeps it owed "
                     "for a later post. Pass one (harmonic-forge#1751).")
    # F1751 preclose pass 1: l1-post checks the handoff's board fields on the
    # board projects.toml names, so an override board would pass here and refuse
    # after the issue exists. The override is refused in this mode.
    if args.project_owner or args.project_number:
        refuse("--handoff-file uses the board projects.toml maps for the repo, the one "
                     "l1-post checks; --project-owner/--project-number are refused with it. "
                     "Nothing was filed (harmonic-forge#1751).")
    # An R-0109 trigger the handoff declares needs a pitch verdict, which can be
    # recorded only on an existing issue (AC4): file, record it, then post.
    if args.mutates_live:
        refuse("--mutates-live declares an R-0109 pitch-inspection trigger, and its "
                     "verdict can be recorded only once the issue exists. File without "
                     "--handoff-file, record the verdict (tools/gh/pitch_receipt.py record "
                     "--issue <N> --check7 <clear|trip>), then post the handoff with l1-post. "
                     "Nothing was filed (harmonic-forge#1751 AC4).")
    if args.body_file == "-":
        refuse("--handoff-file needs --body-file to name a file, not stdin: the dry-run "
                     "receipt binds its content (harmonic-forge#1751).")
    return True


def _caller_dir() -> Path:
    """The directory the caller ran the filing from (pitch-inspection change 1):
    `HF_CALLER_CWD` as `_caller_path` consumed it, else this process's cwd."""
    return Path(_caller_path.CONSUMED or os.getcwd())


def _read_handoff_file(refuse, args) -> str | None:
    """The handoff, read as l1_post reads a body (regular, non-symlink), with
    its issue-number placeholder required (AC2). Refuses before any network."""
    import l1_post
    path = Path(args.handoff_file)
    if path.is_symlink() or not path.is_file():
        refuse(f"--handoff-file {args.handoff_file} must name a regular, non-symlink file.")
        return None
    try:
        body = path.read_text(encoding="utf-8")
    except OSError as exc:
        refuse(f"cannot read --handoff-file {args.handoff_file}: {exc}")
        return None
    problems = l1_post.issue_placeholder_problems(body, args.repo)
    if problems:
        refuse("--handoff-file: " + "; ".join(problems)
               + ". Nothing was filed (harmonic-forge#1751 AC2).")
        return None
    return body


def _handoff_board(refuse, repo: str) -> tuple[str, str] | None:
    """Pitch-inspection change 2: a --handoff-file filing needs its board,
    since the board write and the handoff's board-field check both follow
    creation. No board, or one that does not resolve, refuses before creation."""
    try:
        board = resolve_board_for_repo(repo)
    except (SystemExit, Exception) as exc:
        why = str(exc) if isinstance(exc, SystemExit) else f"{type(exc).__name__}: {exc}"
        refuse(f"{why}\n--handoff-file: the board for {repo} does not resolve, so the "
               "board write and the handoff's board-field check cannot follow creation. "
               "Nothing was filed; fix the mapping, or file without --handoff-file "
               "(harmonic-forge#1751).")
        return None
    if not board or not board[0] or not board[1]:
        refuse(f"--handoff-file: no project board is configured for {repo}, so the "
               "handoff's board fields cannot be written. Nothing was filed; file without "
               "--handoff-file (harmonic-forge#1751).")
        return None
    return board


def _origin_main_sha(cwd: Path) -> tuple[str | None, str]:
    """origin/main's SHA after `git fetch origin main` in `cwd` (the caller's
    checkout, where the child l1-post resolves it), or (None, why)."""
    try:
        fetch = subprocess.run(["git", "fetch", "--quiet", "origin", "main"], cwd=cwd,
                               capture_output=True, text=True, check=False)
        if fetch.returncode:
            return None, (f"`git fetch origin main` failed in {cwd}: "
                          f"{(fetch.stderr or '').strip() or f'exit {fetch.returncode}'}")
        rev = subprocess.run(["git", "rev-parse", "--verify", "refs/remotes/origin/main^{commit}"],
                             cwd=cwd, capture_output=True, text=True, check=False)
    except OSError as exc:
        return None, f"git could not run in {cwd}: {exc}"
    if rev.returncode or not rev.stdout.strip():
        return None, f"origin/main does not resolve in {cwd}: {(rev.stderr or '').strip()}"
    return rev.stdout.strip(), ""


def _handoff_pre_issue(refuse, args, body: str, labels: list[str], board, milestones,
                       skip: set[str]) -> None:
    """AC1: every l1-post handoff check, run before the issue exists against
    the values this filing sets (`l1_post.pre_issue_steps`), refused together.
    Under --dry-run each refusal is its own defect, and the steps named in
    `skip`, whose input was already refused, do not run (harmonic-forge#1879)."""
    import l1_post
    cwd = _caller_dir()
    sha, why = _origin_main_sha(cwd)
    if sha is None:
        refuse(f"--handoff-file: {why}. Nothing was filed (harmonic-forge#1751).")
        return
    pre = l1_post.PreIssue(
        repo=args.repo, labels=labels, tier=args.tier, theme=args.theme, venture=args.venture,
        milestone=args.milestone if milestones else None, milestone_titles=sorted(milestones or {}),
        board=board, sha=sha, cwd=cwd, board_check=filing_board_field_errors)
    steps = l1_post.pre_issue_steps(
        body, pre, plan_first=args.plan_first, mutates_live=args.mutates_live,
        cross_repo=args.cross_repo, milestone_ack=None)
    groups = [[step] for step in steps if step.name not in skip] if args.dry_run else [steps]
    for group in groups:
        try:
            l1_post._collect(group)
        except SystemExit as exc:
            if args.dry_run and not str(exc).startswith("[l1-post] "):
                raise
            refuse(f"the handoff would be refused, so nothing was filed "
                   f"(harmonic-forge#1751):\n{exc}")


def _filled_path(handoff_file: str, issue: int) -> Path:
    """`<stem>.<N><suffix>` beside the handoff file, absolute."""
    path = Path(handoff_file).resolve()
    return path.with_name(f"{path.stem}.{issue}{path.suffix}")


def _write_filled(path: Path, body: str, issue: int) -> bool:
    """AC2: the handoff with every placeholder outside fenced blocks filled in,
    written to a new file (exclusive create). False when it was not written."""
    import l1_post
    try:
        with open(path, "x", encoding="utf-8") as handle:
            handle.write(l1_post.fill_issue_placeholders(body, issue))
    except OSError as exc:
        print(f"[GH] ERROR: the filled handoff {path} was not written: {exc}", file=sys.stderr)
        return False
    return True


def _handoff_flags(args) -> list[str]:
    # --cross-repo is the one flag left to forward: --mutates-live is refused in
    # this mode (F1751 preclose pass 1) and --milestone-ack was deleted (F1751
    # sticky-wicket PATCH), so no forwarded flag carries a value to re-split.
    return ["--cross-repo"] if args.cross_repo else []


def _handoff_route(args, filled: Path | None) -> dict:
    """AC8: the owed route names the filled file and every l1-post flag. A file
    this run did not write is never named (F1751 preclose pass 1): the route
    then renders the generic `--file <handoff.md>` command."""
    route = {"kind": "handoff", "plan_first": args.plan_first, "flags": _handoff_flags(args)}
    if filled is not None:
        route["file"] = str(filled)
    return route


def _run_l1_post(l1_args: list[str], cwd: Path) -> int:
    """One child `mise run l1-post` from the caller's directory (pitch-inspection
    change 1), so a consuming repo's own entry (HRSE2's tools worktree) runs it.
    Output streams to the caller; the exit code is the only result read."""
    try:
        return subprocess.run(["mise", "run", "l1-post", "--", *l1_args], cwd=cwd,
                              check=False).returncode
    except OSError as exc:
        print(f"[GH] ERROR: `mise run l1-post` could not run in {cwd}: {exc}", file=sys.stderr)
        return 127


def _post_handoff(args, issue_url: str, issue: int, filled: Path, unfinished: list[str]) -> None:
    """AC7: re-resolve origin/main, then l1-post's dry run and, only when it
    is clean, the real post. Each miss is one `unfinished` entry (AC8); the
    obligation is cleared by l1-post's own discharge, never here."""
    repair = handoff_owed.discharge_command(args.repo, issue, _handoff_route(args, filled))
    cwd = _caller_dir()
    # Pitch-inspection change 3: re-fetched immediately before the dry run, so
    # main moving during creation never strands the run.
    sha, why = _origin_main_sha(cwd)
    if sha is None:
        unfinished.append(f"handoff post: {why}, so l1-post was not run; {repair}")
        return
    l1_args = ["--repo", args.repo, "--issue", str(issue), "--kind", "handoff",
               "--file", str(filled), "--sha", sha, "--branch", "main",
               "--plan-first", args.plan_first, *_handoff_flags(args)]
    if _run_l1_post([*l1_args, "--dry-run"], cwd) != 0:
        unfinished.append(f"handoff dry run: `mise run l1-post` refused the filled handoff (see "
                          f"its output above), so nothing was posted; fix {filled}, then {repair}")
        return
    clear = handoff_owed.clear_command(f"{args.repo}#{issue}")
    if _run_l1_post(l1_args, cwd) != 0:
        unfinished.append(f"handoff post: `mise run l1-post` failed after a clean dry run. The "
                          f"handoff may have posted with only its read-back failing, so check "
                          f"{issue_url} first: if it is there, {clear}; if not, {repair}")
        return
    if any(e.get("repo") == args.repo and e.get("issue") == issue
           for e in handoff_owed.outstanding(handoff_owed.session_id())):
        unfinished.append(f"handoff post: l1-post exited 0 but the obligation still stands, so "
                          f"the post is unconfirmed. Check {issue_url} first: if the handoff is "
                          f"there, {clear}; if not, {repair}")
        return
    print(f"[GH] handoff posted on {issue_url}")


def _handoff_then_exit(args, issue_url: str, unfinished: list[str],
                       filed: tuple[int, Path, str] | None) -> int:
    """The post-create exit. A --handoff-file filing writes its filled handoff
    (AC2), so the owed route's file exists whatever else failed, then, with
    every step finished, posts it (AC7); with any step unfinished it posts
    nothing, keeps the obligation and says not to re-run the filing (AC8).
    Without --handoff-file this is `_post_create_exit`, unchanged (AC9)."""
    if filed is not None:
        issue, filled, _body = filed
        repair = handoff_owed.discharge_command(args.repo, issue, _handoff_route(args, filled))
        # The filled handoff was written at creation, before the route was
        # recorded (F1751 preclose pass 1); a failed write is already unfinished.
        if not unfinished and filled is not None:
            _contained(unfinished, "handoff post", repair,
                       _post_handoff, args, issue_url, issue, filled, unfinished)
    code = _post_create_exit(issue_url, unfinished)
    if code and getattr(args, "handoff_file", None) is not None:
        print(f"[GH] Do not re-run this filing command: {issue_url} exists, and a re-run files "
              "a duplicate. Finish the steps above on that issue (harmonic-forge#1751).",
              file=sys.stderr)
    return code


def _refuse_second_repo(refuse) -> None:
    """harmonic-forge#1117's second-`--repo` refusal, reported through `refuse`
    so a --dry-run lists it as a defect (harmonic-forge#1879)."""
    parser = SimpleNamespace(error=refuse)
    _caller_path.refuse_repo_override(parser, 'gh-new-issue')


class _Defects(list):
    """harmonic-forge#1879: what a --dry-run found. `collecting` turns on once
    argv has been read as a dry run; until then nothing is caught."""

    collecting = False


def _print_defects(defects: list[str]) -> None:
    for message in defects:
        print(f"[GH] defect: {'; '.join(message.splitlines())}", file=sys.stderr)
    if defects:
        print(f"[GH] dry run: {len(defects)} defect(s); nothing was filed.", file=sys.stderr)


def _report_unfinished_dry_run(run):
    """harmonic-forge#1879: a check that could not run is not a clean result.
    Under --dry-run, an exit or error before the end prints the defects found so
    far and one line naming it. A real run passes through unchanged."""
    @functools.wraps(run)
    def main() -> int:
        defects = _Defects()
        try:
            return run(defects)
        except (Exception, SystemExit) as exc:
            if not defects.collecting:
                raise
            _print_defects(defects)
            why = "; ".join(str(exc).splitlines())
            print(f"[GH] dry run did not finish, so it is not clean: {type(exc).__name__}: {why}. "
                  "Nothing was filed.", file=sys.stderr)
            return 2
    return main


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(description="Create a GitHub issue and optionally add it to a project board")
    parser.add_argument("--repo", required=True, help="Target repo, e.g. vitalharmony/hrse (no default — must be explicit)")
    parser.add_argument("--title", default=None, help="Issue title (required unless --defer-existing)")
    parser.add_argument("--body", default="", help="Issue body (prefer --body-file)")
    parser.add_argument(
        "--body-file", default=None, metavar="PATH",
        help="Read the issue body from a file. PREFERRED over --body "
             "(harmonic-forge#266): prose passed as a shell argument gets "
             "corrupted by backtick command substitution, printf %% specifiers, "
             "and dropped apostrophes in single-quoted strings. Use '-' for stdin.",
    )
    parser.add_argument("--labels", default="feature", help="Comma-separated labels")
    parser.add_argument(
        "--project-owner", default=None,
        help="Override the board owner derived from --repo (harmonic-forge#107). "
             "Rarely needed; the repo->board map is authoritative.",
    )
    parser.add_argument(
        "--project-number", default=None,
        help="Override the board number derived from --repo (harmonic-forge#107). "
             "Rarely needed; the repo->board map is authoritative.",
    )
    parser.add_argument(
        "--tier", choices=("fast", "standard", "deep"), default=None,
        help="Complexity tier for the board's Tier field (harmonic-forge#257) — "
             "the model-routing signal, not a forecast. REQUIRED wherever the "
             "board defines Tier, as --theme and --venture are (harmonic-forge#1748).",
    )
    parser.add_argument(
        "--theme", default=None,
        help="Board Theme field (hrse#966) — what capability this issue is "
             "about. REQUIRED wherever the board defines Theme (harmonic-forge#1748). "
             "No fixed choice list here: options differ per board "
             "(harmonic-forge#300) and are read live before the issue is "
             "created; an unmatched value refuses with the board's option list.",
    )
    parser.add_argument(
        "--venture", default=None,
        help="Board Venture field (hrse#966) — whose work this is. Same "
             "required, live-validated shape as --theme, not hardcoded here.",
    )
    parser.add_argument(
        "--handoff-exception", default=None, choices=handoff_owed.EXCEPTIONS,
        help="Claim one of R-0039's four filing-bar exceptions, so this "
             "filing owes no Lane 1 handoff (harmonic-forge#687). REQUIRES "
             "--handoff-exception-reason, which is posted to the issue as a "
             "comment — an exception claimed is an exception recorded "
             "(R-0352's deferral shape). Not a way to file without a "
             "handoff: it is a way to state, publicly, which rule permits it.",
    )
    parser.add_argument(
        "--handoff-exception-reason", default=None, metavar="TEXT",
        help="Why R-0039's exception applies. Free text, mandatory whenever "
             "--handoff-exception is given, and written to the issue.",
    )
    parser.add_argument(
        "--blocked-by", default=None, metavar="OWNER/REPO#N",
        help="harmonic-forge#1381: the blocker a `blocked-on-prerequisite` "
             "exception names. REQUIRED with that exception, refused with any "
             "other; written as the native `blocked_by` link before the reason "
             "comment, so closing the blocker can report this issue as owed.",
    )
    parser.add_argument(
        "--milestone", default=None, metavar="TITLE",
        help="Milestone title, e.g. '2.7' — release membership (harmonic-forge#283). "
             "REQUIRED for a repo that uses milestones; ignored where none exist. "
             "Every issue goes into a numbered release (R-0485); if none fits, "
             "propose a new one. An unset milestone reads identically to a deliberate 'in no release'.",
    )
    parser.add_argument(
        "--deferral-trigger", default=None, metavar="TEXT",
        help="harmonic-forge#1382: REQUIRED when --milestone names a parking "
             "milestone (open, not the current release, e.g. a "
             "future release): the observable event that ends the deferral. In "
             "'Later' it says what is missing to choose a release. Posted "
             "with --deferral-owner as the R-0352 deferral comment, which "
             "replaces the handoff obligation. Refused with --handoff-exception.",
    )
    parser.add_argument(
        "--parked-with-handoff", default=None, metavar="TEXT",
        help="harmonic-forge#1749: file into a future numbered release (a parking "
             "milestone, never 'Later') with its Lane 1 handoff still owed. The "
             "handoff follows, carrying this reason as l1-post's milestone ack. Posts "
             "no R-0352 deferral. Refused with the deferral pair, "
             "--handoff-exception or --defer-existing, and for a repo whose "
             "projects.toml entry has no active_milestones.",
    )
    parser.add_argument(
        "--defer-existing", type=int, default=None, metavar="N",
        help="Retry the R-0352 deferral for existing issue N in a parking "
             "milestone (no new filing); clears its handoff obligation "
             "(harmonic-forge#1382). With --handoff-exception awaiting-ui-grant "
             "and --handoff-exception-reason instead of the deferral pair, "
             "records that exception on N while its handoff waits on the "
             "operator's UI plan grant (harmonic-forge#1680).",
    )
    parser.add_argument(
        "--deferral-owner", default=None, metavar="TEXT",
        help="harmonic-forge#1382: the named lane or the operator who owns the "
             "deferral (R-0352); in 'Later', who decides the release. Required "
             "with --deferral-trigger.",
    )
    parser.add_argument(
        "--parent", default=None, metavar="N|none",
        help="harmonic-forge#2151: only with --milestone Later, and required there: "
             "the epic this issue belongs to, or 'none'. A child of an epic is "
             "refused, since it takes a numbered release. Writes no link.",
    )
    parser.add_argument(
        "--no-prior-owner", default=None, metavar="REASON",
        help="R-0397 (harmonic-forge#1032): file even though the pre-create "
             "title search printed candidate prior owners, or the follow-up "
             "check (harmonic-forge#1825) found an open issue cross-referencing "
             "the same parent. The reason says why none of them owns this work, "
             "and is posted as a comment on the created issue. Never skips either check.",
    )
    parser.add_argument(
        "--escape-of", default=None, metavar="KEY",
        help="harmonic-forge#1248: this bug escaped the closed issue KEY (a "
             "repo-prefixed key such as F1230). Appends `Escape-of: KEY` to the "
             "body and records one `escape.filed` telemetry event after filing.",
    )
    parser.add_argument(
        "--handoff-file", default=None, metavar="PATH",
        help="harmonic-forge#1751: file AND hand off in one pass. The Lane 1 handoff "
             "carries `{ISSUE}` (or `#ISSUE`), including in its Issue section's GitHub "
             "URL. Every l1-post handoff check runs before the issue is created; then "
             "the issue is filed, the board written, the number filled in "
             "(<file stem>.<N><suffix>), and the handoff posted by `mise run l1-post` "
             "(--dry-run, then the post) from the caller's directory. Requires "
             "--plan-first, a resolvable board with --tier/--theme/--venture for each "
             "field it defines, the current-release milestone and a clean --dry-run "
             "of this exact command first. Refused with --handoff-exception, the "
             "deferral pair and --parked-with-handoff.",
    )
    parser.add_argument("--plan-first", choices=("true", "false"), default=None,
                        help="--handoff-file only, required there: l1-post's --plan-first.")
    parser.add_argument("--mutates-live", action="store_true",
                        help="--handoff-file only: l1-post's --mutates-live.")
    parser.add_argument("--cross-repo", action="store_true",
                        help="--handoff-file only: l1-post's --cross-repo.")
    parser.add_argument("--dry-run", action="store_true",
                        help="Run every pre-create check, file nothing and print every defect "
                             "(harmonic-forge#1879). With --handoff-file, a clean run records the "
                             "receipt the real run requires (harmonic-forge#1751).")
    return parser


#: What a --handoff-file filing created: (issue number, filled handoff or None, handoff text).
_Filed = tuple[int, Path | None, str | None] | None


@dataclass
class _Filing:
    """One filing's arguments and what the checks before creation learned about it.
    Each step of `main` names the fields it sets."""

    parser: argparse.ArgumentParser
    args: argparse.Namespace
    defects: _Defects
    handoff_mode: bool = False
    stdin_refused: bool = False
    deferral_given: tuple[bool, ...] = ()
    parked: bool = False
    handoff_body: str | None = None
    body: str = ""
    body_refused: bool = False
    milestones: dict[str, int] = field(default_factory=dict)
    labels: list[str] = field(default_factory=list)
    milestone_number: int | None = None
    parking: bool = False
    milestone_refused: bool = False
    gate_board: tuple[str, str] | None = None

    def refuse(self, message: str) -> None:
        """Exit at the first problem in a real run; collect it and go on in a dry run."""
        if not self.args.dry_run:
            self.parser.error(message)
        self.defects.append(message)


def _read_args(parser: argparse.ArgumentParser, defects: _Defects) -> _Filing:
    """Parse the command line. Sets `handoff_mode` and `stdin_refused`; under --dry-run
    it also clears each flag --handoff-file refused, so no later check counts it again."""
    args = parser.parse_args()
    if args.dry_run and args.defer_existing is not None:
        parser.error("--dry-run checks a new filing; --defer-existing files nothing and "
                     "writes at once. Pass one (harmonic-forge#1879).")
    defects.collecting = args.dry_run

    filing = _Filing(parser, args, defects)
    filing.handoff_mode = _handoff_file_flag_errors(filing.refuse, args)
    filing.stdin_refused = filing.handoff_mode and args.body_file == "-"
    if filing.handoff_mode and args.dry_run:
        # Each of these was refused just above; no later check counts it again.
        if args.handoff_exception:
            args.handoff_exception = args.handoff_exception_reason = args.blocked_by = None
        args.deferral_trigger = args.deferral_owner = args.parked_with_handoff = None
        args.project_owner = args.project_number = None
        args.mutates_live = False
    return filing


def _defer_mode(filing: _Filing) -> int:
    """harmonic-forge#1382 C2: the deferral retry for an existing issue. The exit code."""
    args, parser = filing.args, filing.parser
    if args.parked_with_handoff is not None:
        parser.error("--parked-with-handoff files a new issue; --defer-existing "
                     "files nothing. Pass one (harmonic-forge#1749).")
    # harmonic-forge#1680: awaiting-ui-grant is the one exception claimable
    # after filing; it takes a reason and no deferral pair.
    if args.handoff_exception == handoff_owed.AWAITING_UI_GRANT:
        if not (args.handoff_exception_reason or "").strip():
            parser.error("--handoff-exception awaiting-ui-grant requires "
                         "--handoff-exception-reason.")
        if (why := ui_change_refusal(args.handoff_exception_reason)) is not None:
            parser.error(f"--handoff-exception awaiting-ui-grant: {why}.")
        if args.deferral_trigger or args.deferral_owner:
            parser.error("--handoff-exception awaiting-ui-grant takes no "
                         "--deferral-trigger/--deferral-owner.")
        if args.title:
            parser.error("--defer-existing files nothing: drop --title.")
        apply_project_identity(args.repo)
        return _defer_existing_ui(args)
    if not all((v or "").strip() for v in (args.deferral_trigger, args.deferral_owner)):
        parser.error("--defer-existing requires --deferral-trigger and --deferral-owner.")
    if args.title or args.handoff_exception:
        parser.error("--defer-existing files nothing: drop --title and --handoff-exception.")
    apply_project_identity(args.repo)
    return _defer_existing(args)


def _check_flags(filing: _Filing) -> None:
    """Refuse what argv alone shows is wrong. Sets `deferral_given` and `parked`."""
    args, refuse = filing.args, filing.refuse
    if not args.title:
        refuse("--title is required.")
    _caller_path.resolve_args(args, 'body_file', 'handoff_file')  # harmonic-forge#1117 AC2
    if args.escape_of is not None and _escape_of_repo(args.escape_of) is None:
        refuse(f"--escape-of {args.escape_of!r} is not a known repo-prefixed "
                     "issue key (e.g. F1230, H2562).")
    _refuse_second_repo(refuse)
    if args.no_prior_owner is not None and not args.no_prior_owner.strip():
        refuse("--no-prior-owner needs a non-empty reason (R-0397).")

    # harmonic-forge#687 AC3. A reasonless exception is refused at the parser,
    # BEFORE the issue is created -- so the run fails without having filed
    # anything, rather than filing and then discovering the escape hatch was
    # malformed. `argparse.error()` exits 2 and prints usage, which is the
    # same shape every other bad-flag combination here gets.
    mark = len(filing.defects)  # one refusal for the exception-reason group (harmonic-forge#1879)
    if args.handoff_exception and not (args.handoff_exception_reason or "").strip():
        refuse(
            "--handoff-exception requires --handoff-exception-reason. R-0039's "
            "exceptions are recorded, not merely claimed: the reason is posted "
            "to the issue, which is what makes an exception auditable instead "
            "of an assertion.")
    if args.handoff_exception_reason and not args.handoff_exception:
        refuse(
            "--handoff-exception-reason without --handoff-exception names no "
            "rule. Pass one of: " + ", ".join(handoff_owed.EXCEPTIONS))
    # harmonic-forge#1680: the guard's home-repo half needs no network, so it
    # refuses here, before the issue is created.
    if args.handoff_exception == handoff_owed.AWAITING_UI_GRANT and len(filing.defects) == mark:
        import ui_grant
        if not ui_grant.imc_waiver.is_home_repo(args.repo):
            refuse(f"--handoff-exception awaiting-ui-grant: no UI line is owed in "
                         f"{args.repo}; this exception does not apply.")
        elif (why := ui_change_refusal(args.handoff_exception_reason)) is not None:
            refuse(f"--handoff-exception awaiting-ui-grant: {why}.")
    # harmonic-forge#1381 AC1: a deferral that names a blocker must link it,
    # refused here, before anything is created.
    if args.handoff_exception == BLOCKED_ON_PREREQUISITE and not args.blocked_by:
        refuse(
            "--handoff-exception blocked-on-prerequisite requires --blocked-by "
            "OWNER/REPO#N: the blocker is written as a native blocked_by link, "
            "so closing it reports this issue as owed.")
    if args.blocked_by and args.handoff_exception != BLOCKED_ON_PREREQUISITE:
        refuse("--blocked-by applies only to --handoff-exception "
                     f"{BLOCKED_ON_PREREQUISITE}.")
    if args.blocked_by and _parse_blocker(args.blocked_by) is None:
        refuse(f"--blocked-by {args.blocked_by!r} is not OWNER/REPO#N.")
    # harmonic-forge#1382: the deferral pair is all-or-nothing, and is one
    # discharge route: a filing claims a deferral or an exception, never both.
    deferral_given = filing.deferral_given = tuple(
        bool((v or "").strip()) for v in (args.deferral_trigger, args.deferral_owner))
    if any(deferral_given) and not all(deferral_given):
        refuse("--deferral-trigger and --deferral-owner are required "
                     "together (R-0352: a deferral names its trigger and owner).")
    if any(deferral_given) and args.handoff_exception:
        refuse("--deferral-trigger/--deferral-owner and "
                     "--handoff-exception are two discharge routes; pass one.")
    # harmonic-forge#1749: the parked-with-handoff route is a third, exclusive one.
    filing.parked = args.parked_with_handoff is not None
    if filing.parked:
        if (why := parked_reason_refusal(args.parked_with_handoff)) is not None:
            refuse(f"{why} (harmonic-forge#1749).")
        if any(deferral_given):
            refuse("--parked-with-handoff and --deferral-trigger/--deferral-owner "
                         "are two parking routes; pass one (harmonic-forge#1749).")
        if args.handoff_exception:
            refuse("--parked-with-handoff keeps the handoff owed; it cannot be "
                         "filed with --handoff-exception (harmonic-forge#1749).")


def _read_handoff(filing: _Filing) -> None:
    """Sets `handoff_body`, and refuses a real run with no clean dry run behind it."""
    args = filing.args
    # harmonic-forge#1751: the handoff is read and its placeholder checked before
    # anything else, and the real run needs this exact call's clean --dry-run.
    if filing.handoff_mode:
        filing.handoff_body = _read_handoff_file(filing.refuse, args)
    if filing.handoff_mode and not args.dry_run:
        # F1751 sticky-wicket PATCH: under mise the repair is the mise command,
        # since gate_argv() dropped the wrapper's --repo (post_comment.py's shape).
        rest = [a for a in gate_argv() if a != "--dry-run"] + ["--dry-run"]
        repair = (f"mise run {MISE_TASK} -- {shlex.join(rest)}"
                  if os.environ.get("MISE_TASK_NAME") == MISE_TASK else None)
        refusal = _preflight.require(TOOL_PATH, gate_argv(), repair, extra=args.repo)
        if refusal:
            filing.parser.error(f"{refusal}\nNothing was filed (harmonic-forge#1751).")


def _read_body(filing: _Filing) -> None:
    """Sets `body` and `body_refused`."""
    args, refuse = filing.args, filing.refuse
    # harmonic-forge#266: --body-file is the safe path for prose. --body still
    # works for short bodies, but anything with backticks, apostrophes or
    # percent signs should come from a file rather than survive a trip through
    # shell quoting.
    body = args.body
    body_refused = filing.stdin_refused  # a refused body is empty and unchecked (harmonic-forge#1879)
    if args.body_file is not None:
        if args.body and args.body_file:
            refuse("pass --body or --body-file, not both")
            body_refused = True
        if not body_refused:
            try:
                if args.body_file == "-":
                    body = sys.stdin.read()
                else:
                    with open(args.body_file) as handle:
                        body = handle.read()
            except OSError as exc:
                refuse(f"cannot read --body-file {args.body_file}: {exc}")
                body_refused = True
    if body_refused:
        body = ""
    if args.escape_of is not None:
        body = f"{body or ''}\n\nEscape-of: {args.escape_of}\n"
    if filing.parked:
        body = (f"{body or ''}\n\nParked-with-handoff: {args.milestone} — "
                f"{args.parked_with_handoff.strip()}\n")
    filing.body, filing.body_refused = body, body_refused


def _check_milestone(filing: _Filing) -> None:
    """Refuse a missing, unknown or misused milestone. Reads `milestones`. Sets `labels`,
    `milestone_number`, `parking` and `milestone_refused`."""
    from release_milestone import is_release_title
    args, refuse = filing.args, filing.refuse
    milestones = filing.milestones
    labels = filing.labels = normalise_labels(
        [lbl.strip() for lbl in args.labels.split(",") if lbl.strip()])
    parking = False
    if milestones:
        if args.milestone is None:
            refuse(
                f"--milestone is required for {args.repo} (harmonic-forge#283). "
                "Every issue goes into a numbered release (R-0485). Open releases:\n"
                f"{release_lines(args.repo, milestones)}"
            )
            filing.milestone_refused = True
        elif args.milestone not in milestones:
            refuse(
                f"--milestone {args.milestone!r} is not an open milestone on "
                f"{args.repo}. Valid: {', '.join(sorted(milestones))}. Open releases:\n"
                f"{release_lines(args.repo, milestones)}"
            )
            filing.milestone_refused = True
        elif args.milestone != "Later" and not is_release_title(args.milestone):
            # harmonic-forge#2254: hrse's `Platform` was the last such milestone.
            refuse(
                f"--milestone {args.milestone!r}: it is not a numbered release. Every "
                "issue goes into a numbered release, or into 'Later' when its release "
                "cannot be told yet (R-0485). Open releases:\n"
                f"{release_lines(args.repo, milestones)}"
            )
            filing.milestone_refused = True
        else:
            filing.milestone_number = milestones[args.milestone]
            # harmonic-forge#1382: a parking milestone owes no handoff (R-0404
            # would refuse it) but requires an R-0352 deferral, refused here,
            # before anything is created.
            parking = filing.parking = is_parking_milestone(args.milestone, milestones)
    elif args.milestone is not None:
        print(f"[GH] {args.repo} has no milestones — ignoring --milestone "
              f"{args.milestone!r}.", file=sys.stderr)

    # The parking group refuses once, and not at all on a refused milestone
    # (harmonic-forge#1879).
    mark = len(filing.defects)

    def open_to_refuse() -> bool:
        return not filing.milestone_refused and len(filing.defects) == mark

    # harmonic-forge#2151 (R-0485): `Later` is an intake tray. It never takes an
    # epic or a child of one, and says so before the parking routes are offered.
    intake = parking and args.milestone == "Later"
    is_child = args.parent is not None and args.parent.strip().lower() != "none"
    if open_to_refuse() and intake and (
            args.handoff_exception == "parent-epic"
            or "epic" in (label.lower() for label in labels)):
        refuse(
            "an epic never goes into 'Later' (R-0485, harmonic-forge#2151). File it "
            "into the current release with --handoff-exception parent-epic, or into "
            "a future one with --deferral-trigger and --deferral-owner. Open releases:\n"
            f"{release_lines(args.repo, milestones)}")
    if open_to_refuse() and intake and is_child:
        refuse(
            f"--parent {args.parent}: a child of an epic never goes into 'Later' "
            "(R-0485, harmonic-forge#2151). File it into a numbered release. Open "
            f"releases:\n{release_lines(args.repo, milestones)}")
    if open_to_refuse() and intake and args.parent is None and not filing.handoff_mode:
        refuse(
            "--milestone Later is only for an issue whose release cannot be told yet "
            "(R-0485, harmonic-forge#2151). Say which epic it belongs to with "
            "--parent <N>, or --parent none, and give --deferral-trigger (what is "
            "missing) and --deferral-owner (who decides). Open releases:\n"
            f"{release_lines(args.repo, milestones)}")
    if open_to_refuse() and milestones and args.parent is not None and not intake:
        refuse("--parent applies only to --milestone Later; it writes no link "
               "(harmonic-forge#2151).")
    if open_to_refuse() and parking and args.handoff_exception:
        refuse(
            f"--milestone {args.milestone!r} is a parking milestone on "
            f"{args.repo}: file it with --deferral-trigger and "
            f"--deferral-owner, not --handoff-exception.")
    # harmonic-forge#1751: a --handoff-file filing into a parking milestone
    # is refused by the handoff's own pre-issue milestone step (AC5).
    if (open_to_refuse() and parking and not any(filing.deferral_given) and not filing.parked
            and not filing.handoff_mode):
        refuse(
            f"--milestone {args.milestone!r} is a parking milestone on "
            f"{args.repo} (not the current release). Pick one route: "
            f"--deferral-trigger and --deferral-owner (R-0352), which replace "
            f"the handoff obligation (harmonic-forge#1382), or "
            f"--parked-with-handoff \"<reason>\", which keeps it owed "
            f"(harmonic-forge#1749).")
    if open_to_refuse() and any(filing.deferral_given) and not parking:
        refuse("--deferral-trigger/--deferral-owner apply only to a "
               "filing into a parking milestone (harmonic-forge#1382).")
    # harmonic-forge#1749: only a future numbered release in a repo whose belt
    # filters milestones. The current release and a repo with no
    # milestones are not parking; `Later` owes no handoff (R-0404).
    if open_to_refuse() and filing.parked and not parking:
        refuse(f"--parked-with-handoff applies only to a parking milestone "
               f"(a future release); {args.milestone or '(none)'!r} is not one "
               f"on {args.repo} (harmonic-forge#1749).")
    # Test the property, not one title (F1749 preclose pass 1): the belt only
    # ever activates a numbered release, so any other title would hold the
    # handoff forever.
    if open_to_refuse() and filing.parked and not is_release_title(args.milestone or ""):
        refuse(f"--parked-with-handoff refuses {args.milestone!r}: it is not a "
               "numbered release, so the belt never activates it and the "
               "handoff would wait forever (a Later issue never has a "
               "waiting-on entry, R-0404). Use the deferral pair "
               "(harmonic-forge#1749).")
    if open_to_refuse() and filing.parked and not repo_filters_milestones(args.repo):
        refuse(f"--parked-with-handoff: {args.repo}'s projects.toml entry has no "
               "active_milestones, so the belt would queue the handoff at once "
               "(harmonic-forge#1749). Use the deferral pair.")


def _check_board_pair_and_body(filing: _Filing) -> None:
    """Refuse half a board override, and a body whose label is missing."""
    args, refuse = filing.args, filing.refuse
    # harmonic-forge#329: a half-override is a mistake, not a partial
    # instruction -- and unlike an unmapped repo (below, deliberately still
    # post-create_issue() per #263 AC2: a filed issue with a missing field
    # beats a lost issue), a half-override is knowable from argv alone,
    # before any GitHub call. parser.error() calls sys.exit(), so checking
    # it only AFTER create_issue() left a live, un-boarded issue behind a
    # confusing error instead of a clean refusal -- fixed by moving just
    # this check early, not the whole resolution block.
    if bool(args.project_owner) != bool(args.project_number):
        refuse(
            "--project-owner and --project-number must be given together; "
            "pass both to override the repo->board map, or neither to use it."
        )

    # harmonic-forge#379: warn, never block -- a cleanup issue legitimately
    # names the thing it's cleaning up (e.g. harmonic-forge#319, "Devin
    # scrub, remaining corpus"), so this must never stop the filing.
    for name, note in find_retired_citations(filing.body):
        print(
            f"[GH] WARNING: body backtick-cites `{name}`, which is retired "
            f"-- {note}. Filing anyway; fix the citation if this wasn't "
            f"deliberate.",
            file=sys.stderr,
        )

    # harmonic-forge#778 AC1. #769, #772 and #774 each said Tooling Exception
    # in the body and never carried the arming label, so
    # block_missing_preclose_inspection.py's opt-in gate never armed and
    # #774 merged with no pre-close pass at all. Checked BEFORE
    # create_issue() -- like every other parser.error() above -- so a
    # missing label fails the run without having filed anything, rather than
    # leaving a live, unarmed issue behind a confusing later refusal.
    if (not filing.body_refused and _TOOLING_EXCEPTION_BODY_RE.search(filing.body)
            and "tooling-exception" not in filing.labels):
        refuse(
            "the body declares Tooling Exception but --labels lacks "
            "tooling-exception (harmonic-forge#778) -- add "
            "--labels tooling-exception (plus whatever else you already "
            "passed); that label is what arms the pre-close merge gate."
        )


def _check_board_fields(filing: _Filing) -> None:
    """Sets `gate_board`, and refuses a board field that is missing or not an option."""
    args = filing.args
    gate_board: tuple[str, str] | None
    # harmonic-forge#1748: the handoff that must follow this filing (R-0039) is
    # refused without board Tier/Theme/Venture wherever the board defines them,
    # so a missing or invalid one refuses here, before the issue exists. The
    # board resolves as the post-create block resolves it; an unresolved board
    # is not gated here (that block still reports it, as before).
    if args.project_owner and args.project_number:
        gate_board = (args.project_owner, args.project_number)
    elif filing.handoff_mode:
        gate_board = _handoff_board(filing.refuse, args.repo)
    else:
        try:
            gate_board = resolve_board_for_repo(args.repo)
        except (SystemExit, Exception):
            gate_board = None
    filing.gate_board = gate_board
    # harmonic-forge#1751: in --handoff-file mode this check runs once, as the
    # handoff's own `validate_board_fields_set` pre-issue form (l1_post.PRE_ISSUE).
    if gate_board and gate_board[0] and gate_board[1] and not filing.handoff_mode:
        field_errors = filing_board_field_errors(
            gate_board[0], str(gate_board[1]),
            {"tier": args.tier, "theme": args.theme, "venture": args.venture})
        if field_errors and args.dry_run:
            filing.defects.extend(field_errors)
        elif field_errors:
            filing.parser.error("\n".join(field_errors))


def _check_prior_owners(filing: _Filing) -> None:
    """Refuse a title another issue may already own."""
    args, refuse = filing.args, filing.refuse
    # harmonic-forge#1032 (R-0397): before filing, look for an existing owner.
    # Last pre-create check, so a refusal leaves nothing filed.
    if not args.title:
        return
    try:
        candidates = find_prior_owners(args.repo, args.title)
    except SystemExit as exc:
        # The refusal names --no-prior-owner as the way through a search
        # outage, so the override must be honoured here (preclose finding).
        if args.no_prior_owner is None:
            raise
        print(f"{exc.code}\n[GH] search failed; proceeding on --no-prior-owner.",
              file=sys.stderr)
        candidates = []
    if candidates is None:
        if args.no_prior_owner is None:
            refuse(
                "R-0397: the title has no searchable keyword (4+ characters, "
                "not a stopword), so no prior-owner search could run. Use a "
                'more specific title, or pass --no-prior-owner "<reason>".')
        candidates = []
    # harmonic-forge#1825: an open issue cross-referencing a follow-up's parent
    # on the same subject joins the candidates, under the same refusal and
    # override. A failed read is overridable like a failed search.
    candidates = list(candidates)
    try:
        followups = find_open_followups(args.repo, args.title)
    except SystemExit as exc:
        if args.no_prior_owner is None:
            raise
        print(f"{exc.code}\n[GH] follow-up read failed; proceeding on --no-prior-owner.",
              file=sys.stderr)
        followups = []
    known = {number for number, _, _ in candidates}
    for number, title in followups:
        if number not in known:
            candidates.append((number, "open", title))
            known.add(number)
    for number, state, title in candidates:
        print(f"[GH] candidate prior owner: {args.repo}#{number} ({state}) {title}",
              file=sys.stderr)
    if candidates and args.no_prior_owner is None:
        refuse(
            "R-0397: the candidates above may already own this work. Fold it "
            "into the owner and do not file, or pass "
            '--no-prior-owner "<why none of them owns it>".')
    if args.no_prior_owner is not None:
        print(f"[GH] R-0397 override: {args.no_prior_owner.strip()}", file=sys.stderr)


def _check_handoff(filing: _Filing) -> int | None:
    """The last check, and the end of a dry run: its exit code, or None to go on and file."""
    args = filing.args
    # harmonic-forge#1751 AC1/AC6: every handoff check, before the issue exists.
    if filing.handoff_mode and filing.handoff_body is not None:
        skip = set()
        if filing.milestone_refused:
            skip |= {"validate_milestone_set", "validate_milestone_current"}
        if args.plan_first is None:
            skip.add("validate_plan_first_declared")
        if not filing.gate_board:
            skip.add("validate_board_fields_set")
        _handoff_pre_issue(filing.refuse, args, filing.handoff_body, filing.labels,
                           filing.gate_board, filing.milestones, skip)
    if args.dry_run:
        if filing.defects:
            _print_defects(filing.defects)
            return 2
        then = "to file and hand off" if filing.handoff_mode else "to file"
        print(f"[GH] dry run clean: every pre-create check passed for {args.repo}; nothing "
              f"was filed. Run the same command without --dry-run {then}.")
        if filing.handoff_mode:
            _preflight.record(TOOL_PATH, gate_argv(), extra=args.repo)
        return 0
    return None


def _after_create(filing: _Filing, issue_url: str, unfinished: list[str]) -> tuple[str | None, _Filed]:
    """Every step that needs the new issue's number, each failure added to `unfinished`.
    Returns the route's Path option and, for --handoff-file, what `_handoff_then_exit` posts."""
    args = filing.args
    # harmonic-forge#687: R-0039 makes filing and handing off ONE action, so the
    # obligation is recorded immediately after creation, before any step that
    # can fail once the issue exists (hrse#1919). A failed creation records nothing.
    issue_number = _issue_number(issue_url)
    route_path = None
    # harmonic-forge#1382 P1 and #1578: a post-create step that fails, or raises
    # (`_contained`), is one "<step>: <what did not happen>; <repair>" entry, the later
    # steps still run, and `_post_create_exit` prints them all and exits 1.
    filed: _Filed = None  # harmonic-forge#1751: (number, filled path, handoff)
    if issue_number is None and args.escape_of is not None:
        print(f"[GH] escape-of: not recorded — no issue number in {issue_url}", file=sys.stderr)
    if issue_number is None:
        # harmonic-forge#1578 P4: an unparseable creation URL skips every numbered step.
        skipped = [step for step in (
            "parked-with-handoff route" if filing.parked else
            "Lane 1 handoff post" if filing.handoff_mode else
            "R-0352 deferral" if filing.parking else
            "R-0039 exception record" if args.handoff_exception else "",
            "R-0397 override comment" if args.no_prior_owner is not None else "") if step]
        steps = ("route filing checkpoint" + "".join(f", the {s}" for s in skipped[:-1])
                 + (f" and the {skipped[-1]}" if skipped else ""))
        unfinished.append(
            f"issue number: none could be read from {issue_url}, so the obligation record, the "
            f"{steps} were not "
            "attempted; read the number from the URL and do them on that issue by hand")
    else:
        # harmonic-forge#1749: a parked-with-handoff filing keeps the obligation,
        # with the reason its handoff's --milestone-ack carries.
        # harmonic-forge#1751 AC8: a --handoff-file filing's route names the
        # filled-in file, so every repair is the exact l1-post command.
        filled = _filled_path(args.handoff_file, issue_number) if filing.handoff_mode else None
        # F1751 preclose pass 1: the filled handoff is written before the route is
        # recorded, so the route names a file only when this run wrote it; a file
        # already at that path (another repo's issue N) is never named.
        if filing.handoff_mode and not _contained(
                unfinished, "filled handoff",
                f"write {filled} as the handoff with {{ISSUE}} filled in as {issue_number}",
                _write_filled, filled, filing.handoff_body, issue_number):
            unfinished.append(f"filled handoff: {filled} was not written (it exists already, or "
                              f"its directory is not writable); write the handoff with {{ISSUE}} "
                              f"filled in as {issue_number} to a new file, then post it with "
                              f"the command the obligation names, giving that file as --file")
            filled = None
        filed = (issue_number, filled, filing.handoff_body) if filing.handoff_mode else None
        owed_route = (_handoff_route(args, filled) if filing.handoff_mode else
                      {"kind": "parked-handoff", "milestone": args.milestone,
                       "reason": args.parked_with_handoff.strip()} if filing.parked else
                      {"kind": "deferral", "milestone": args.milestone,
                       "trigger": (args.deferral_trigger or "").strip(),
                       "owner": (args.deferral_owner or "").strip()} if filing.parking else None)
        # P2: the Stop hook cannot name an obligation that was never stored, so
        # a failed write prints its discharge now: the deferral retry, else in words.
        repair = (handoff_owed.discharge_command(args.repo, issue_number, owed_route)
                  if filing.parked or filing.handoff_mode else
                  _repair(lambda: _deferral_retry(args, issue_number)) if filing.parking else
                  f"post the Lane 1 handoff, or the claimed R-0039 exception comment, on {issue_url} by hand")
        if _contained(unfinished, "obligation record", repair, handoff_owed.record,
                      args.repo, issue_number, issue_url, route=owed_route) is False:
            print(f"[GH] ERROR: the handoff obligation for {issue_url} could not "
                  f"be recorded, so no Stop hook will name it. Discharge it by "
                  f"hand:\n  {repair}", file=sys.stderr)
            unfinished.append(f"obligation record: not stored, so no Stop hook will name it; {repair}")
        # harmonic-forge#1232: before `_discharge_exception`, which can return 1,
        # so the filing checkpoint is recorded on every exit below.
        route_path = _route_at_filing(args.repo, filing.body, filing.labels, issue_number, unfinished)
        if args.escape_of is not None:
            _record_escape(args.repo, issue_number, args.escape_of)
        # harmonic-forge#1825 (operator decision 38): the R-0397 override reason
        # is recorded as one comment on the created issue, never in the body,
        # which post_lane1_issue.py owns. Sanitized so free text adds no
        # heading, no extra line and no backticked path.
        if args.no_prior_owner is not None:
            reason = " ".join(args.no_prior_owner.replace("`", "'").split())
            override = f"Prior-owner override (R-0397): {reason}"
            # Sticky-wicket PATCH (AC2 corrected): plain words, in the shape of the
            # obligation record's repair; the reason is the override line printed above.
            by_hand = (f"post the R-0397 override reason printed above as a comment on "
                       f"{issue_url} by hand")
            posted = _contained(unfinished, "R-0397 override comment", by_hand,
                                _post_comment, args.repo, issue_number, override)
            # None: `_contained` already recorded the raise. Anything with no
            # zero `returncode` (a False included) is a failed post.
            if posted is not None and getattr(posted, "returncode", None) != 0:
                print(f"[GH] ERROR: the R-0397 override comment could not be posted to "
                      f"{issue_url}:\n{getattr(posted, 'stderr', '')}", file=sys.stderr)
                unfinished.append(f"R-0397 override comment: not posted; {by_hand}")
        if filing.parked:
            print(f"[GH] parked in {args.milestone} with its handoff owed; post it with:\n  {repair}")
        elif filing.parking:
            if _contained(unfinished, "R-0352 deferral", repair, _post_deferral,
                          args, issue_number, issue_url) is False:
                unfinished.append(f"R-0352 deferral: not posted or not cleared, so the obligation "
                                  f"stands; {repair}")
        # The same early-return shape as the deferral (operator ruling on the
        # sticky-wicket PATCH, 2026-11-25): record it and let the board run.
        # `_discharge_exception` appends its own entry for each step it did not finish.
        else:
            before = len(unfinished)
            clear = _repair(lambda: _discharge_repair(args.repo, issue_number))
            if _contained(unfinished, "R-0039 exception record",
                          f"confirm the blocked_by link if one was given and the exception "
                          f"comment on {issue_url}, then {clear}",
                          _discharge_exception, args, issue_number, issue_url, unfinished) is False \
                    and len(unfinished) == before:
                unfinished.append(f"R-0039 exception record: the exception was not recorded; "
                                  f"post the exception comment on {issue_url}, then {clear}")
    return route_path, filed


def _board_then_exit(filing: _Filing, issue_url: str, unfinished: list[str],
                     route_path: str | None, filed: _Filed) -> int:
    """Add the issue to its board, write the fields, and return the exit code."""
    args = filing.args
    board_fields = _requested(route_path, args.tier, args.theme, args.venture)  # P3
    # harmonic-forge#107: derive from --repo. An explicit override still wins.
    if args.project_owner and args.project_number:
        project_owner, project_number = args.project_owner, args.project_number
        print(f"[GH] Board overridden explicitly: {project_owner}/#{project_number}")
    else:
        try:
            project_owner, project_number = resolve_board_for_repo(args.repo)
        except (SystemExit, Exception) as exc:
            # Post-verdict finding 4 and #1578: an unmapped repo, or any exception
            # from the lookup, is one more unfinished step, not an exit that hides them.
            print(str(exc) if isinstance(exc, SystemExit) else
                  f"[GH] ERROR: board resolution raised {type(exc).__name__}: {exc}", file=sys.stderr)
            unfinished.append(f"board resolution: the board for {args.repo} was not resolved (see the "
                              f"[GH] line), so the board add and {_not_attempted(board_fields)}; map "
                              f"the repo in projects.toml, then add {issue_url} to its board and set them by hand")
            return _handoff_then_exit(args, issue_url, unfinished, filed)

    if not project_owner or not project_number:
        print("[GH] No project board configured — skipping board-add.")
        # harmonic-forge#263: a requested board field with no board to write it
        # to is not success. The issue itself is kept (a missing field beats a lost issue).
        requested = [f"--{name} {value}" for name, value in
                     (("tier", args.tier), ("theme", args.theme), ("venture", args.venture))
                     if value is not None]
        if requested:
            print(f"[GH] ERROR: {', '.join(requested)} was requested but these are board "
                  f"fields and no board is configured, so nothing was written. Issue "
                  f"created: {issue_url}", file=sys.stderr)
            fields = "/".join(board_fields)
            unfinished.append(f"board fields: no board is configured, so {fields} not written; "
                              f"set {fields} on the board by hand")
        return _handoff_then_exit(args, issue_url, unfinished, filed)

    board_failures: list[str] = []
    ok = _contained(unfinished, "board add", f"add {issue_url} to board #{project_number} if it is "
                    f"not there, then set {'/'.join(board_fields)} by hand",
                    add_to_board, issue_url, project_owner, project_number, args.tier,
                    args.theme, args.venture, route_path, failures=board_failures)
    unfinished.extend(board_failures)
    if ok is False and not board_failures:
        unfinished.append("board add or field write: did not finish (see the [GH] lines above); "
                          "set the requested fields on the board by hand")
    return _handoff_then_exit(args, issue_url, unfinished, filed)


@_report_unfinished_dry_run
def main(defects: _Defects) -> int:
    filing = _read_args(build_parser(), defects)
    args = filing.args
    # harmonic-forge#1382 C2: the deferral retry for an existing issue.
    if args.defer_existing is not None:
        return _defer_mode(filing)
    _check_flags(filing)
    _read_handoff(filing)
    _read_body(filing)
    # harmonic-forge#283: requiredness is derived from live state — does this
    # repo use milestones at all? — rather than a hardcoded per-repo list.
    # A repo with none (openclaw-projects) is never gated;
    # nothing invents a per-issue milestone concept for a repo that decided
    # against having one.
    # harmonic-forge#804: act as the repo's own account. Deliberately AFTER the flag
    # validation above: a malformed invocation must exit 2 without a network probe.
    # harmonic-forge#1579 ruling D13: an overlay-only repo has no board, so the
    # filing refuses before any gh call and before the issue exists, not after
    # (the board step would refuse post-create and leave an un-boarded issue).
    refuse_overlay_only_board(args.repo, "board item-add (refused before the issue is created)")
    apply_project_identity(args.repo)
    filing.milestones = fetch_milestones(args.repo)
    _check_milestone(filing)
    _check_board_pair_and_body(filing)
    _check_board_fields(filing)
    _check_prior_owners(filing)
    if (code := _check_handoff(filing)) is not None:
        return code

    print(f"[GH] Creating issue in {args.repo}")

    issue_url = create_issue(args.repo, args.title, filing.body, filing.labels,
                             filing.milestone_number)
    if issue_url is None:
        return 1

    unfinished: list[str] = []
    route_path, filed = _after_create(filing, issue_url, unfinished)
    return _board_then_exit(filing, issue_url, unfinished, route_path, filed)


def _repair(build: Callable[..., str], *args: Any) -> str:
    """harmonic-forge#1578: a repair command's text, built so that a build which
    raises still yields an entry instead of an exception past the summary."""
    try:
        return build(*args)
    except Exception as exc:
        return f"(the repair command could not be built: {type(exc).__name__}: {exc}; see the [GH] lines above)"


def _contained(unfinished: list[str], step: str, repair: str, fn: Callable[..., Any],
               *args: Any, **kw: Any) -> Any:
    """harmonic-forge#1578 AC3: run one post-create step; an Exception from it (not
    SystemExit, which keeps its own handler) is one more unfinished step. None if raised."""
    try:
        return fn(*args, **kw)
    except Exception as exc:
        print(f"[GH] ERROR: {step} raised {type(exc).__name__}: {exc}\n  {repair}", file=sys.stderr)
        unfinished.append(f"{step}: raised {type(exc).__name__}; {repair}")
        return None


def _post_create_exit(issue_url: str, unfinished: list[str]) -> int:
    """harmonic-forge#1382 P1: the one exit after the post-create steps. 0, or 1 naming
    each unfinished step and its repair, with no claim about the others (#1578 AC4)."""
    if not unfinished:
        return 0
    print(f"[GH] ERROR: {issue_url} was filed, but {len(unfinished)} post-create "
          "step(s) did not finish:", file=sys.stderr)
    for entry in unfinished:
        print(f"[GH]   - {entry}", file=sys.stderr)
    return 1


def _print_owed() -> None:
    """Print this session's outstanding handoffs and how to discharge them.
    harmonic-forge#687: here, around `main()`, so every exit prints it,
    including exits nobody has written yet."""
    owed = handoff_owed.outstanding(handoff_owed.session_id())
    if not owed:
        return
    print("\n[GH] R-0039: filing and handing off are ONE action. Still owed:",
          file=sys.stderr)
    for entry in owed:
        print(f"[GH]   {entry.get('repo')}#{entry.get('issue')} "
              f"{entry.get('url', '')}", file=sys.stderr)
        try:
            print(f"[GH]     "
                  f"{handoff_owed.discharge_command(str(entry.get('repo')), int(entry.get('issue')), entry.get('route'))}",
                  file=sys.stderr)
        except (TypeError, ValueError):
            continue


def main_with_route_check() -> int:
    """`main()` with the one route check around it (harmonic-forge#1232)."""
    _ROUTE_STATE.update(path=None, written=False)
    try:
        return main()
    finally:
        _print_route_unwritten()


if __name__ == "__main__":
    code = main_with_route_check()
    _print_owed()
    sys.exit(code)
